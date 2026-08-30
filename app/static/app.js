/* Vantic video launcher console.
 *
 * No framework, no build step, nothing loaded from off the box. The panel has
 * to come up on a phone browser with the appliance completely offline.
 */
(function () {
  "use strict";

  var POLL_MS = 2000;
  var VIEWS = ["overview", "media", "playback", "audio", "network", "storage", "system"];

  var state = {
    view: "overview",
    status: null,
    files: [],
    picked: {},
    upload: null,
    liveTimer: null,
    statusTimer: null,
    volumeHeld: false,
    boostKey: "",
    netLoaded: false,
    storageLoaded: false
  };

  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text !== undefined) { node.textContent = text; }
    return node;
  }

  /* ------------------------------------------------------------ plumbing */

  function toast(message, kind) {
    var box = $("toast");
    box.textContent = message;
    box.className = "toast show " + (kind || "");
    window.clearTimeout(box._timer);
    box._timer = window.setTimeout(function () { box.className = "toast " + (kind || ""); }, 4600);
  }

  function request(method, url, body) {
    var options = { method: method, headers: {} };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    return fetch(url, options).then(function (response) {
      var type = response.headers.get("content-type") || "";
      if (type.indexOf("application/json") === -1) {
        return response.text().then(function (text) {
          return { ok: response.ok, message: text, status: response.status };
        });
      }
      return response.json().then(function (data) {
        if (data.ok === undefined) { data.ok = response.ok; }
        data.status = response.status;
        return data;
      });
    });
  }

  function act(method, url, body, options) {
    var opts = options || {};
    var button = opts.button;
    if (button) { button.classList.add("is-busy"); }
    return request(method, url, body).then(function (data) {
      if (!opts.quiet || !data.ok) {
        toast(data.message || (data.ok ? "done" : "that did not work"), data.ok ? "good" : "bad");
      }
      return data;
    }).catch(function (error) {
      toast("the console could not reach the box: " + error, "bad");
      return { ok: false, message: String(error) };
    }).then(function (data) {
      if (button) { button.classList.remove("is-busy"); }
      return data;
    });
  }

  function bytes(value) {
    if (value === null || value === undefined || isNaN(value)) { return "unknown"; }
    var units = ["B", "KB", "MB", "GB", "TB"];
    var size = Number(value);
    var index = 0;
    while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
    return (index === 0 ? size.toFixed(0) : size.toFixed(1)) + " " + units[index];
  }

  function clock(seconds) {
    if (seconds === null || seconds === undefined || isNaN(seconds)) { return "0:00"; }
    var total = Math.max(0, Math.floor(seconds));
    var hours = Math.floor(total / 3600);
    var minutes = Math.floor((total % 3600) / 60);
    var secs = total % 60;
    var pad = function (n) { return n < 10 ? "0" + n : String(n); };
    return (hours ? hours + ":" + pad(minutes) : String(minutes)) + ":" + pad(secs);
  }

  function uptime(seconds) {
    if (!seconds) { return "unknown"; }
    var days = Math.floor(seconds / 86400);
    var hours = Math.floor((seconds % 86400) / 3600);
    var minutes = Math.floor((seconds % 3600) / 60);
    if (days) { return days + "d " + hours + "h"; }
    if (hours) { return hours + "h " + minutes + "m"; }
    return minutes + "m";
  }

  /* ------------------------------------------------------------ confirm sheet */

  function confirmSheet(options) {
    return new Promise(function (resolve) {
      var sheet = $("sheet");
      $("sheetTitle").textContent = options.title;
      $("sheetBody").textContent = options.body;
      $("sheetConfirm").textContent = options.confirmLabel || "Confirm";
      $("sheetConfirm").className = "btn " + (options.tone || "danger");
      $("sheetCancel").textContent = "Cancel";

      var wrap = $("sheetPromptWrap");
      var input = $("sheetPrompt");
      if (options.prompt || options.freeText) {
        wrap.classList.remove("hidden");
        $("sheetPromptLabel").textContent = options.promptLabel || "Type to confirm";
        input.value = options.value || "";
        input.placeholder = options.prompt || "";
      } else {
        wrap.classList.add("hidden");
      }

      sheet.hidden = false;
      window.setTimeout(function () { (options.prompt ? input : $("sheetConfirm")).focus(); }, 30);

      function close(result) {
        sheet.hidden = true;
        $("sheetConfirm").onclick = null;
        $("sheetCancel").onclick = null;
        sheet.onclick = null;
        document.removeEventListener("keydown", onKey);
        resolve(result);
      }
      function onKey(event) { if (event.key === "Escape") { close(false); } }

      $("sheetConfirm").onclick = function () {
        if (options.freeText) {
          var typed = input.value.trim();
          if (!typed) { toast("that cannot be empty", "bad"); return; }
          close(typed);
          return;
        }
        if (options.prompt && input.value.trim() !== options.prompt) {
          toast("that did not match, nothing was changed", "bad");
          return;
        }
        close(true);
      };
      $("sheetCancel").onclick = function () { close(false); };
      sheet.onclick = function (event) { if (event.target === sheet) { close(false); } };
      document.addEventListener("keydown", onKey);
    });
  }

  /* ------------------------------------------------------------ routing */

  function show(view) {
    if (VIEWS.indexOf(view) === -1) { view = "overview"; }
    state.view = view;
    Array.prototype.forEach.call(document.querySelectorAll(".view"), function (node) {
      node.classList.toggle("is-active", node.dataset.view === view);
    });
    Array.prototype.forEach.call(document.querySelectorAll(".railbtn"), function (node) {
      node.classList.toggle("is-active", node.dataset.view === view);
    });
    if (window.location.hash !== "#" + view) {
      window.history.replaceState(null, "", "#" + view);
    }
    if (view === "media" || view === "storage") { loadMedia(); }
    if (view === "audio") { loadDevices(false); }
    if (view === "network" && !state.netLoaded) { loadNetwork(); }
    if (view === "storage") { loadStorage(); }
    if (view === "system") { loadSystem(); }
    window.scrollTo(0, 0);
  }

  /* ------------------------------------------------------------ status */

  function lamp(id, level, label) {
    var node = $(id).closest("[data-stage]") || $(id).parentElement;
    if (node) { node.setAttribute("data-state", level); }
    $(id).textContent = label;
  }

  function renderStatus(data) {
    state.status = data;
    var player = data.player || {};
    var unit = data.unit || {};
    var audio = data.audio || {};
    var config = data.config || {};
    var running = unit.active === "active" || unit.active === "dev";
    var playing = running && player.connected;

    var top = $("topLamp");
    top.setAttribute("data-state", playing ? "ok" : (running ? "warn" : "fault"));
    $("topLampText").textContent = playing ? "On air" : (running ? "Starting" : "Stopped");

    /* signal chain, the one place the whole pipeline is visible at once */
    var file = data.active_media;
    if (file && !data.active_media_exists) {
      lamp("chSourceState", "fault", "missing");
      $("chSourceValue").textContent = file;
      $("chSourceDetail").textContent = "the file is no longer in the library";
    } else if (file) {
      lamp("chSourceState", "ok", "loaded");
      $("chSourceValue").textContent = file;
      $("chSourceDetail").textContent = describeLoop(data.playback || {});
    } else {
      lamp("chSourceState", "warn", "idle");
      $("chSourceValue").textContent = "address screen";
      $("chSourceDetail").textContent = "no video set";
    }

    var hwdec = player.hwdec_current;
    if (!player.connected) {
      lamp("chDecodeState", "fault", "down");
      $("chDecodeValue").textContent = "no player";
      $("chDecodeDetail").textContent = player.error || "";
    } else if (!hwdec || hwdec === "no") {
      lamp("chDecodeState", "warn", "software");
      $("chDecodeValue").textContent = player.video_codec || "software decode";
      $("chDecodeDetail").textContent = "the processor is doing the work";
    } else {
      lamp("chDecodeState", "ok", hwdec);
      $("chDecodeValue").textContent = player.video_codec || "hardware decode";
      $("chDecodeDetail").textContent = "graphics accelerated";
    }

    if (!player.connected) {
      lamp("chDisplayState", "fault", "no output");
      $("chDisplayValue").textContent = "not running";
      $("chDisplayDetail").textContent = "";
    } else {
      lamp("chDisplayState", "ok", "live");
      $("chDisplayValue").textContent = player.width && player.height
        ? player.width + " by " + player.height
        : "playing";
      $("chDisplayDetail").textContent = "DRM direct to the graphics chip";
    }

    if (!audio.device) {
      lamp("chAudioState", "fault", "none");
      $("chAudioValue").textContent = "no output";
      $("chAudioDetail").textContent = audio.reason || "no usable device found";
    } else {
      lamp("chAudioState", player.mute ? "warn" : "ok", player.mute ? "muted" : (audio.kind || "out"));
      $("chAudioValue").textContent = audio.device;
      $("chAudioDetail").textContent = (audio.mode === "manual" ? "chosen by hand" : "chosen automatically");
    }

    /* readouts */
    $("roPlayer").textContent = unit.active + (unit.enabled ? ", " + unit.enabled : "");
    $("roFile").textContent = player.filename || file || "nothing";
    var volume = player.connected && player.volume !== null && player.volume !== undefined
      ? Math.round(player.volume) : config.volume;
    $("roVolume").textContent = volume + (player.mute ? " (muted)" : "");
    $("svcPlayer").textContent = unit.active;

    if (!state.volumeHeld) {
      $("volume").value = volume;
      $("volumeValue").textContent = volume;
    }
    $("btnMute").textContent = player.mute ? "Unmute" : "Mute";
    $("btnMute").dataset.mute = player.mute ? "1" : "0";

    /* transport */
    var percent = 0;
    if (player.duration && player.time_pos) {
      percent = Math.max(0, Math.min(100, (player.time_pos / player.duration) * 100));
    }
    $("npBar").style.width = percent + "%";
    $("npPosition").textContent = clock(player.time_pos);
    $("npDuration").textContent = clock(player.duration);
    $("npLoop").textContent = describeLoop(data.playback || {});

    syncPlaybackForm(config);
    trackBoost(data.boost || {});
  }

  function describeLoop(playback) {
    if (playback.loop_mode === "count") { return "repeats " + playback.loop_count + " times"; }
    if (playback.loop_mode === "once") { return "plays once and holds"; }
    return "loops forever";
  }

  var playbackTouched = false;

  function syncPlaybackForm(config) {
    if (playbackTouched) { return; }
    var radio = document.querySelector('input[name="loopMode"][value="' + config.loop_mode + '"]');
    if (radio) { radio.checked = true; }
    /* Never rewrite a field the operator is inside. A poll landing mid entry
     * would otherwise leave a repeat count nobody chose. */
    if (document.activeElement !== $("loopCount")) { $("loopCount").value = config.loop_count; }
    $("muteOnBoot").checked = !!config.mute_on_boot;
    $("infoScreen").checked = !!config.show_info_screen_when_idle;
    if ($("hwdec").value !== config.hwdec) { $("hwdec").value = config.hwdec; }
  }

  /* A boost runs for minutes. Report the transitions, never the same thing
   * every two seconds, and never as a toast that sits over the controls. */
  function trackBoost(boost) {
    var key = (boost.state || "idle") + ":" + (boost.output || "");
    if (boost.state === "running") {
      $("libCount").textContent = "boosting " + (boost.percent || 0) + "%";
      state.boostKey = key;
      return;
    }
    if (key === state.boostKey || !state.boostKey) { state.boostKey = key; return; }
    state.boostKey = key;
    if (boost.state === "done") {
      toast(boost.message || "the louder copy is ready", "good");
      loadMedia(true);
    } else if (boost.state === "error") {
      toast("boost failed: " + (boost.message || "unknown reason"), "bad");
    }
  }

  function pollStatus() {
    return request("GET", "/api/status").then(function (data) {
      if (data && data.config && data.status !== 401) {
        renderStatus(data);
        return;
      }
      /* An answer the panel cannot read is not the same as a healthy box, and
       * leaving the last good reading on screen would say it was. */
      offline(data && data.status === 401 ? "Signed out" : "No answer");
    }).catch(function () {
      offline("No answer");
    });
  }

  function offline(label) {
    var top = $("topLamp");
    top.setAttribute("data-state", "fault");
    $("topLampText").textContent = label;
    ["chSourceState", "chDecodeState", "chDisplayState", "chAudioState"].forEach(function (id) {
      lamp(id, "fault", "unknown");
    });
  }

  /* ------------------------------------------------------------ monitor */

  function grabFrame() {
    var img = $("frame");
    var url = "/api/frame.jpg?t=" + Date.now();
    var probe = new Image();
    probe.onload = function () {
      img.src = url;
      img.hidden = false;
      $("frameEmpty").classList.add("hidden");
    };
    probe.onerror = function () {
      img.hidden = true;
      $("frameEmpty").classList.remove("hidden");
      $("frameEmpty").querySelector("p").textContent =
        "No frame available. The player has to be running to capture one.";
    };
    probe.src = url;
  }

  function wireMonitor() {
    $("btnGrab").onclick = grabFrame;
    $("liveFrame").onchange = function () {
      window.clearInterval(state.liveTimer);
      state.liveTimer = null;
      if ($("liveFrame").checked) {
        grabFrame();
        state.liveTimer = window.setInterval(grabFrame, 5000);
      }
    };
    $("btnRefreshChain").onclick = function () { pollStatus(); grabFrame(); };
  }

  /* ------------------------------------------------------------ media */

  function loadMedia(force) {
    return request("GET", "/api/media").then(function (data) {
      if (!data || !data.files) { return; }
      state.files = data.files;
      renderLibrary();
      renderSizes();
      if (data.disk) { $("roDisk").textContent = bytes(data.disk.free) + " free"; }
    }).catch(function () { /* keep the last list on screen */ });
  }

  function activeName() {
    return state.status && state.status.config ? state.status.config.active_media : null;
  }

  function renderLibrary() {
    var list = $("library");
    var active = activeName();
    list.textContent = "";
    $("libCount").textContent = state.files.length;

    if (!state.files.length) {
      var empty = el("li", "item");
      empty.style.gridTemplateColumns = "1fr";
      empty.appendChild(el("div", "item-name", "The library is empty."));
      empty.appendChild(el("div", "item-meta", "Drop a video above and it appears here."));
      list.appendChild(empty);
      updateSelectionUi();
      return;
    }

    state.files.forEach(function (file) {
      var item = el("li", "item" + (file.name === active ? " active" : "") +
        (state.picked[file.name] ? " picked" : ""));

      var check = document.createElement("input");
      check.type = "checkbox";
      check.checked = !!state.picked[file.name];
      check.setAttribute("aria-label", "Select " + file.name);
      check.onchange = function () {
        if (check.checked) { state.picked[file.name] = true; } else { delete state.picked[file.name]; }
        item.classList.toggle("picked", check.checked);
        updateSelectionUi();
      };
      item.appendChild(check);

      var poster = el("div", "poster");
      if (file.thumb || file.has_video !== false) {
        var img = document.createElement("img");
        img.loading = "lazy";
        img.alt = "";
        img.src = "/api/media/" + encodeURIComponent(file.name) + "/thumb";
        img.onerror = function () { poster.textContent = ""; poster.appendChild(placeholder()); };
        poster.appendChild(img);
      } else {
        poster.appendChild(placeholder());
      }
      if (file.name === active) {
        poster.appendChild(el("span", "badge", "On air"));
      }
      item.appendChild(poster);

      var body = el("div", "item-body");
      body.appendChild(el("div", "item-name", file.name));
      var bits = [bytes(file.size)];
      if (file.duration) { bits.push(clock(file.duration)); }
      if (file.width && file.height) { bits.push(file.width + " by " + file.height); }
      if (file.video_codec) { bits.push(file.video_codec); }
      bits.push(file.audio_codec ? file.audio_codec : "no audio");
      body.appendChild(el("div", "item-meta", bits.join("  ·  ")));

      var actions = el("div", "item-actions");
      actions.appendChild(button("Set active", "btn small primary", function (node) {
        act("POST", "/api/media/" + encodeURIComponent(file.name) + "/activate", undefined,
          { button: node }).then(refreshAll);
      }, file.name === active));
      actions.appendChild(button("Rename", "btn small", function () { renameFile(file.name); }));
      actions.appendChild(button("Boost audio", "btn small", function (node) {
        act("POST", "/api/media/" + encodeURIComponent(file.name) + "/boost", undefined,
          { button: node });
      }, !file.audio_codec));
      actions.appendChild(button("Delete", "btn small danger", function () {
        deleteFiles([file.name]);
      }));
      body.appendChild(actions);

      item.appendChild(body);
      list.appendChild(item);
    });
    updateSelectionUi();
  }

  function placeholder() {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#i-film");
    svg.appendChild(use);
    return svg;
  }

  function button(label, cls, handler, disabled) {
    var node = el("button", cls, label);
    node.type = "button";
    if (disabled) { node.disabled = true; }
    node.onclick = function () { handler(node); };
    return node;
  }

  function updateSelectionUi() {
    var count = Object.keys(state.picked).length;
    var bulk = $("btnDeleteSelected");
    bulk.classList.toggle("hidden", count === 0);
    bulk.textContent = "Delete " + count + " selected";
    $("selectAll").checked = count > 0 && count === state.files.length;
  }

  function renameFile(name) {
    confirmSheet({
      title: "Rename file",
      body: "Give this clip a name someone will recognise in six months. Keep the file extension.",
      confirmLabel: "Rename",
      tone: "primary",
      freeText: true,
      value: name,
      promptLabel: "File name"
    }).then(function (typed) {
      if (!typed || typed === name) { return; }
      act("POST", "/api/media/" + encodeURIComponent(name) + "/rename", { name: typed })
        .then(function () { loadMedia(true); refreshAll(); });
    });
  }

  function deleteFiles(names) {
    var many = names.length > 1;
    confirmSheet({
      title: many ? "Delete " + names.length + " files" : "Delete file",
      body: many
        ? "These files are removed from the box for good. This cannot be undone."
        : "Delete " + names[0] + " for good? This cannot be undone.",
      confirmLabel: "Delete"
    }).then(function (yes) {
      if (!yes) { return; }
      act("POST", "/api/media/delete", { names: names }).then(function () {
        state.picked = {};
        loadMedia(true);
        refreshAll();
      });
    });
  }

  function wireMedia() {
    var zone = $("dropzone");
    var input = $("fileInput");

    /* A label wrapping a hidden input is not focusable, which left no keyboard
     * path to the console's main job. A real button opens the picker instead. */
    $("btnPickFile").onclick = function () { input.click(); };

    input.addEventListener("change", function () {
      if (input.files && input.files.length) { startUpload(input.files[0]); }
      input.value = "";
    });

    ["dragenter", "dragover"].forEach(function (name) {
      zone.addEventListener(name, function (event) {
        event.preventDefault();
        event.stopPropagation();
        zone.classList.add("hover");
      });
    });
    ["dragleave", "drop"].forEach(function (name) {
      zone.addEventListener(name, function (event) {
        event.preventDefault();
        event.stopPropagation();
        zone.classList.remove("hover");
      });
    });
    zone.addEventListener("drop", function (event) {
      var files = event.dataTransfer && event.dataTransfer.files;
      if (files && files.length) { startUpload(files[0]); }
    });

    window.addEventListener("dragover", function (event) { event.preventDefault(); });
    window.addEventListener("drop", function (event) { event.preventDefault(); });

    $("btnCancelUpload").onclick = function () { if (state.upload) { state.upload.abort(); } };
    $("selectAll").onchange = function () {
      state.picked = {};
      if ($("selectAll").checked) {
        state.files.forEach(function (file) { state.picked[file.name] = true; });
      }
      renderLibrary();
    };
    $("btnDeleteSelected").onclick = function () {
      var names = Object.keys(state.picked);
      if (names.length) { deleteFiles(names); }
    };

    window.addEventListener("beforeunload", function (event) {
      if (state.upload) { event.preventDefault(); event.returnValue = ""; }
    });
  }

  var ALLOWED = [".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"];

  function startUpload(file) {
    if (!file) { return; }
    if (state.upload) { toast("an upload is already running", "bad"); return; }

    var dot = file.name.lastIndexOf(".");
    var ext = dot === -1 ? "" : file.name.slice(dot).toLowerCase();
    if (ALLOWED.indexOf(ext) === -1) {
      toast("that file type is not accepted. Use " + ALLOWED.join(" "), "bad");
      return;
    }

    var box = $("uploadBox");
    box.classList.remove("hidden");
    $("upName").textContent = file.name;
    $("upPercent").textContent = "0%";
    $("upBar").style.width = "0%";
    $("upRate").textContent = bytes(file.size);

    var started = Date.now();
    var xhr = new XMLHttpRequest();
    state.upload = xhr;
    xhr.open("PUT", "/api/media/upload?filename=" + encodeURIComponent(file.name), true);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");

    xhr.upload.onprogress = function (event) {
      if (!event.lengthComputable) { return; }
      var percent = Math.round((event.loaded / event.total) * 100);
      $("upPercent").textContent = percent + "%";
      $("upBar").style.width = percent + "%";
      var elapsed = (Date.now() - started) / 1000;
      if (elapsed > 1) {
        var rate = event.loaded / elapsed;
        var left = rate > 0 ? Math.round((event.total - event.loaded) / rate) : 0;
        $("upRate").textContent = bytes(rate) + "/s, about " + clock(left) + " left";
      }
    };

    function finish() {
      state.upload = null;
      box.classList.add("hidden");
    }

    xhr.onload = function () {
      finish();
      var data = {};
      try { data = JSON.parse(xhr.responseText); } catch (error) { data = {}; }
      if (xhr.status >= 200 && xhr.status < 300 && data.ok) {
        toast(data.message || "stored", "good");
      } else {
        toast(data.message || ("the upload was refused with status " + xhr.status), "bad");
      }
      loadMedia(true);
    };
    xhr.onerror = function () { finish(); toast("the upload stopped, the connection dropped", "bad"); };
    xhr.onabort = function () { finish(); toast("upload cancelled", "bad"); };
    xhr.send(file);
  }

  /* ------------------------------------------------------------ playback */

  function wirePlayback() {
    $("loopChoices").addEventListener("change", function () { playbackTouched = true; });
    ["loopCount", "muteOnBoot", "infoScreen", "hwdec"].forEach(function (id) {
      ["change", "input", "focus"].forEach(function (name) {
        $(id).addEventListener(name, function () { playbackTouched = true; });
      });
    });

    $("btnApplyPlayback").onclick = function (event) {
      var mode = document.querySelector('input[name="loopMode"]:checked');
      act("POST", "/api/playback", {
        loop_mode: mode ? mode.value : "forever",
        loop_count: Number($("loopCount").value) || 3,
        mute_on_boot: $("muteOnBoot").checked,
        show_info_screen_when_idle: $("infoScreen").checked,
        hwdec: $("hwdec").value
      }, { button: event.currentTarget }).then(function () {
        playbackTouched = false;
        refreshAll();
      });
    };
  }

  /* ------------------------------------------------------------ audio */

  function loadDevices(force) {
    var method = force ? "POST" : "GET";
    var url = force ? "/api/audio/rescan" : "/api/audio/devices";
    if (force) { toast("scanning the audio outputs", "good"); }
    return request(method, url).then(function (data) {
      if (!data || !data.scan) { return; }
      renderDevices(data);
    }).catch(function () { /* leave what is on screen */ });
  }

  function renderDevices(data) {
    var scan = data.scan || {};
    var devices = scan.devices || [];
    var current = data.state || {};

    $("audioInUse").textContent = current.device
      ? current.device + "  " + (current.kind || "") + "  " + (current.reason || "")
      : (current.reason || "nothing selected yet");

    var list = $("deviceList");
    list.textContent = "";

    var auto = el("label", "device");
    var autoInput = document.createElement("input");
    autoInput.type = "radio";
    autoInput.name = "audioDevice";
    autoInput.value = "auto";
    autoInput.checked = data.mode !== "manual";
    autoInput.onchange = function () {
      act("POST", "/api/audio/select", { mode: "auto" }).then(function () { loadDevices(false); });
    };
    auto.appendChild(autoInput);
    var autoBody = el("span", "device-body");
    autoBody.appendChild(el("b", null, "Choose automatically"));
    autoBody.appendChild(el("span", "device-meta",
      "Picks the best output every time the player starts, preferring a television that is actually plugged in."));
    auto.appendChild(autoBody);
    list.appendChild(auto);

    if (!devices.length) {
      var none = el("p", "hint", (scan.errors && scan.errors.length)
        ? scan.errors.join(". ")
        : "No playback devices found on this box.");
      list.appendChild(none);
      return;
    }

    devices.forEach(function (device) {
      var label = el("label", "device" + (device.available ? "" : " down"));
      var radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "audioDevice";
      radio.value = device.alsa;
      radio.checked = data.mode === "manual" && data.configured === device.alsa;
      radio.onchange = function () {
        act("POST", "/api/audio/select", { mode: "manual", device: device.alsa })
          .then(function () { loadDevices(false); });
      };
      label.appendChild(radio);

      var body = el("span", "device-body");
      body.appendChild(el("b", null, device.label));
      var bits = [device.alsa, device.kind];
      bits.push(device.available ? "ready" : "will not open");
      if (device.kind === "hdmi") {
        if (device.connected === true) { bits.push("display attached"); }
        else if (device.connected === false) { bits.push("no display attached"); }
      }
      if (device.monitor) { bits.push(device.monitor); }
      if (device.note) { bits.push(device.note); }
      body.appendChild(el("span", "device-meta", bits.join("  ·  ")));
      label.appendChild(body);
      list.appendChild(label);
    });
  }

  function releaseVolume() {
    state.volumeHeld = false;
  }

  function wireAudio() {
    $("btnRescan").onclick = function (event) {
      var node = event.currentTarget;
      node.classList.add("is-busy");
      loadDevices(true).then(function () { node.classList.remove("is-busy"); });
    };

    var slider = $("volume");
    ["pointerdown", "keydown", "touchstart"].forEach(function (name) {
      slider.addEventListener(name, function () { state.volumeHeld = true; }, { passive: true });
    });
    slider.addEventListener("input", function () {
      state.volumeHeld = true;
      $("volumeValue").textContent = slider.value;
    });
    /* Every path out of dragging clears the hold, so a lost pointerup on a
     * phone cannot freeze the readout for the rest of the session. */
    ["change", "pointerup", "pointercancel", "touchend", "touchcancel", "blur"].forEach(function (name) {
      slider.addEventListener(name, releaseVolume);
    });
    slider.addEventListener("change", function () {
      request("POST", "/api/audio/volume", { volume: Number(slider.value) })
        .catch(function () { toast("the volume did not stick", "bad"); })
        .then(releaseVolume);
    });

    $("btnMute").onclick = function (event) {
      var next = event.currentTarget.dataset.mute !== "1";
      act("POST", "/api/audio/mute", { mute: next }, { quiet: true }).then(pollStatus);
    };

    $("btnTone").onclick = function (event) {
      var node = event.currentTarget;
      var selected = document.querySelector('input[name="audioDevice"]:checked');
      var device = selected && selected.value !== "auto" ? selected.value : null;
      confirmSheet({
        title: "Play a test tone",
        body: "This plays a loud 1 kHz tone through the speakers at the current level.",
        confirmLabel: "Play the tone",
        tone: "warn"
      }).then(function (yes) {
        if (!yes) { return; }
        return act("POST", "/api/audio/test", { device: device }, { button: node });
      }).then(function (data) {
        if (!data || data.ok || !data.busy) { return; }
        return confirmSheet({
          title: "Pause playback for the tone",
          body: "The video is using that output. The screen goes dark for a couple of seconds while the tone plays, then playback comes back.",
          confirmLabel: "Pause and play the tone",
          tone: "warn"
        }).then(function (yes) {
          if (!yes) { return; }
          return act("POST", "/api/audio/test", { device: device, interrupt: true }, { button: node });
        });
      });
    };
  }

  /* ------------------------------------------------------------ network */

  function loadNetwork() {
    return request("GET", "/api/network").then(function (data) {
      if (!data || !data.interfaces) { return; }
      state.netLoaded = true;
      renderNetwork(data);
    }).catch(function () { /* keep what is shown */ });
  }

  function renderNetwork(data) {
    var list = $("interfaceList");
    list.textContent = "";
    var addresses = [];

    data.interfaces.forEach(function (iface) {
      var row = el("div", "iface");
      row.setAttribute("data-state", iface.carrier ? "ok" : "fault");
      row.appendChild(el("i", "lamp"));

      var body = el("div", "iface-body");
      body.appendChild(el("div", "iface-name mono", iface.name));
      var bits = [iface.carrier ? "cable connected" : "no cable"];
      if (iface.addresses.length) {
        bits.push(iface.addresses.join(", "));
        iface.addresses.forEach(function (a) { addresses.push(a.split("/")[0]); });
      } else {
        bits.push("no address");
      }
      if (iface.gateway) { bits.push("via " + iface.gateway); }
      if (iface.speed) { bits.push(iface.speed); }
      if (iface.mac) { bits.push(iface.mac); }
      if (!iface.wired) { bits.push("wireless, shown but not configured here"); }
      body.appendChild(el("div", "iface-meta mono", bits.join("  ·  ")));
      row.appendChild(body);
      list.appendChild(row);
    });

    if (!data.interfaces.length) {
      list.appendChild(el("p", "hint", "No wired interfaces were found on this box."));
    }

    /* Only wired ports are configurable: a wireless adapter needs a netplan
     * wifis block with credentials, which this appliance does not do. */
    var wired = data.interfaces.filter(function (iface) { return iface.wired; });
    var select = $("netInterface");
    var chosen = data.config.interface || (wired[0] && wired[0].name) || "";
    select.textContent = "";
    wired.forEach(function (iface) {
      var option = document.createElement("option");
      option.value = iface.name;
      option.textContent = iface.name + (iface.carrier ? "" : "  (no cable)");
      option.selected = iface.name === chosen;
      select.appendChild(option);
    });
    if (!wired.length) {
      var option = document.createElement("option");
      option.value = "";
      option.textContent = "no wired port found";
      select.appendChild(option);
    }

    var method = data.config.managed ? data.config.method : "dhcp";
    var radio = document.querySelector('input[name="netMethod"][value="' + method + '"]');
    if (radio) { radio.checked = true; }
    $("staticFields").classList.toggle("hidden", method !== "static");
    if (data.config.address) { $("netAddress").value = data.config.address; }
    if (data.config.gateway) { $("netGateway").value = data.config.gateway; }
    if (data.config.nameservers && data.config.nameservers.length) {
      $("netDns").value = data.config.nameservers.join(", ");
    } else if (data.nameservers && data.nameservers.length && !$("netDns").value) {
      $("netDns").value = data.nameservers.join(", ");
    }
    if (!$("netHostname").value) { $("netHostname").value = data.hostname; }
    $("webPort").value = data.web_port;

    $("roHost").textContent = data.hostname;
    $("topAddress").textContent = addresses.length ? addresses[0] + ":" + data.web_port : "no address";
  }

  function wireNetwork() {
    $("btnRefreshNet").onclick = loadNetwork;

    Array.prototype.forEach.call(document.querySelectorAll('input[name="netMethod"]'), function (node) {
      node.addEventListener("change", function () {
        $("staticFields").classList.toggle("hidden", node.value !== "static");
      });
    });

    $("btnApplyNet").onclick = function (event) {
      // currentTarget is null by the time the confirm sheet resolves, so the
      // button is captured while the event is still being dispatched.
      var node = event.currentTarget;
      var method = document.querySelector('input[name="netMethod"]:checked');
      var payload = {
        interface: $("netInterface").value,
        method: method ? method.value : "dhcp",
        address: $("netAddress").value.trim(),
        gateway: $("netGateway").value.trim(),
        nameservers: $("netDns").value.trim(),
        hostname: $("netHostname").value.trim().toLowerCase()
      };
      var moving = payload.method === "static";
      confirmSheet({
        title: "Apply network settings",
        body: moving
          ? "The console moves to " + (payload.address.split("/")[0] || "the new address") +
            ". This page stops responding. Open the new address to carry on."
          : "The interface goes back to asking the router for an address. This page may stop responding.",
        confirmLabel: "Apply",
        tone: "warn"
      }).then(function (yes) {
        if (!yes) { return; }
        node.classList.add("is-busy");
        request("POST", "/api/network", payload).then(function (data) {
          node.classList.remove("is-busy");
          toast(data.message || "applied", data.ok ? "good" : "bad");
          if (data.ok) { announceMove(payload.address.split("/")[0], null); }
          loadNetwork();
        }).catch(function () {
          node.classList.remove("is-busy");
          announceMove(payload.address.split("/")[0], null);
        });
      });
    };

    $("btnNetDhcp").onclick = function (event) {
      var node = event.currentTarget;
      confirmSheet({
        title: "Hand the interface back to DHCP",
        body: "The box asks the router for an address again. The address it gets may be different, and the television always shows the current one.",
        confirmLabel: "Hand back",
        tone: "warn"
      }).then(function (yes) {
        if (!yes) { return; }
        act("POST", "/api/network/dhcp", undefined, { button: node }).then(loadNetwork);
      });
    };

    $("btnApplyPort").onclick = function (event) {
      var port = Number($("webPort").value);
      confirmSheet({
        title: "Change the console port",
        body: "The console restarts on port " + port + ". This page stops responding and you carry on at the new port.",
        confirmLabel: "Change port",
        tone: "warn"
      }).then(function (yes) {
        if (!yes) { return; }
        request("POST", "/api/network/port", { port: port }).then(function (data) {
          toast(data.message || "moving", data.ok ? "good" : "bad");
          if (data.ok) { announceMove(null, port); }
        }).catch(function () { announceMove(null, port); });
      });
    };
  }

  function announceMove(address, port) {
    var host = address || window.location.hostname;
    var next = port || Number($("webPort").value) || window.location.port;
    var url = "http://" + host + ":" + next + "/";
    var body = $("sheetBody");
    $("sheetTitle").textContent = "The console has moved";
    body.textContent = "";
    body.appendChild(document.createTextNode("Carry on at "));
    var link = el("a", null, url);
    link.href = url;
    body.appendChild(link);
    body.appendChild(document.createTextNode(
      ". If it does not answer, the television is showing the current address."));
    $("sheetPromptWrap").classList.add("hidden");
    $("sheetConfirm").textContent = "Open it";
    $("sheetConfirm").className = "btn primary";
    $("sheetConfirm").onclick = function () { window.location.href = url; };
    $("sheetCancel").textContent = "Stay here";
    $("sheetCancel").onclick = function () { $("sheet").hidden = true; };
    $("sheet").hidden = false;
  }

  /* ------------------------------------------------------------ storage */

  function loadStorage() {
    return request("GET", "/api/storage").then(function (data) {
      if (!data || !data.usage) { return; }
      state.storageLoaded = true;
      renderStorage(data);
    }).catch(function () { /* keep what is shown */ });
  }

  function renderStorage(data) {
    var use = data.usage;
    var total = use.total || 1;
    var pct = function (value) { return Math.max(0, Math.min(100, (value / total) * 100)) + "%"; };

    document.querySelector('.meter-seg[data-seg="media"]').style.width = pct(use.media_bytes);
    document.querySelector('.meter-seg[data-seg="thumbs"]').style.width = pct(use.thumb_bytes);
    document.querySelector('.meter-seg[data-seg="other"]').style.width =
      pct(Math.max(0, use.used - use.media_bytes - use.thumb_bytes));

    $("stMedia").textContent = bytes(use.media_bytes);
    $("stThumbs").textContent = bytes(use.thumb_bytes);
    $("stOther").textContent = bytes(Math.max(0, use.used - use.media_bytes - use.thumb_bytes));
    $("stFree").textContent = bytes(use.free);
    $("stPath").textContent = use.path;
    $("stCount").textContent = use.file_count;
    $("stHeadroom").textContent = bytes(use.headroom);
    $("stDevice").textContent = use.device
      ? use.device + (use.external ? "  external" : "  internal")
      : "";

    var list = $("driveList");
    list.textContent = "";
    (data.devices || []).forEach(function (device) {
      var card = el("div", "drive" + (device.usable ? "" : " blocked"));
      var top = el("div", "drive-top");
      top.appendChild(el("span", "drive-name", device.model));
      top.appendChild(el("span", "drive-meta mono", bytes(device.size)));
      card.appendChild(top);

      var bits = [device.path];
      bits.push(device.fstype || "no filesystem");
      if (device.label) { bits.push(device.label); }
      if (device.mountpoint) { bits.push("mounted at " + device.mountpoint); }
      if (device.in_use_for_media) { bits.push("holding the media library"); }
      if (device.removable) { bits.push("removable"); }
      card.appendChild(el("div", "drive-meta mono", bits.join("  ·  ")));

      if (device.reason) {
        card.appendChild(el("div", "drive-meta", device.reason));
      } else {
        var actions = el("div", "actions");
        if (device.in_use_for_media) {
          actions.appendChild(button("Move library back to internal", "btn", function (node) {
            storageAction({ action: "use-internal" }, node,
              "Move the library back to internal storage",
              "The videos are copied back onto the internal disk and the drive is released. Nothing is deleted from the drive.",
              null);
          }));
        } else {
          actions.appendChild(button("Use for media library", "btn primary", function (node) {
            storageAction({ action: "use-external", device: device.path, confirm: device.path }, node,
              "Use this drive for the media library",
              "The current videos are copied onto " + device.path +
              " and the library moves there for good, including after a reboot.",
              device.path);
          }, !device.fstype));
          actions.appendChild(button("Format as ext4", "btn danger", function (node) {
            storageAction({ action: "format", device: device.path, confirm: device.path, label: "VLAUNCH" }, node,
              "Erase this drive",
              "Everything on " + device.path + " is destroyed and the drive is rebuilt as an empty ext4 filesystem.",
              device.path);
          }));
        }
        card.appendChild(actions);
      }
      list.appendChild(card);
    });

    if (!(data.devices || []).length) {
      list.appendChild(el("p", "hint", "No drives were found beyond the one this box boots from."));
    }
  }

  function wireStorage() {
    $("btnRefreshDisk").onclick = function (event) {
      var node = event.currentTarget;
      node.classList.add("is-busy");
      loadStorage().then(function () { node.classList.remove("is-busy"); });
    };
  }

  function storageAction(payload, node, title, body, prompt) {
    confirmSheet({
      title: title,
      body: body,
      confirmLabel: "Continue",
      prompt: prompt,
      promptLabel: prompt ? "Type the device path to confirm" : null
    }).then(function (yes) {
      if (!yes) { return; }
      act("POST", "/api/storage/action", payload, { button: node }).then(function () {
        loadStorage();
        loadMedia(true);
      });
    });
  }

  function renderSizes() {
    var list = $("sizeList");
    if (!list) { return; }
    list.textContent = "";
    var sorted = state.files.slice().sort(function (a, b) { return b.size - a.size; }).slice(0, 8);
    if (!sorted.length) {
      list.appendChild(el("li", null, "Nothing stored yet."));
      return;
    }
    sorted.forEach(function (file) {
      var row = el("li");
      row.appendChild(el("span", null, file.name));
      row.appendChild(el("b", "mono", bytes(file.size)));
      list.appendChild(row);
    });
  }

  /* ------------------------------------------------------------ system */

  function loadSystem() {
    return request("GET", "/api/system").then(function (data) {
      if (!data || !data.hostname) { return; }
      $("roUptime").textContent = uptime(data.uptime);
      $("roHost").textContent = data.hostname;
      $("roDisk").textContent = data.disk_human.free + " free";
      $("svcPlayer").textContent = data.player.active;
      $("svcWeb").textContent = data.web.active;
      if (data.addresses.length) {
        $("topAddress").textContent = data.addresses[0] + ":" + data.port;
      }
    }).catch(function () { /* keep the last values */ });
  }

  function wireSystem() {
    $("btnRestart").onclick = restartPlayer;
    $("btnRestart2").onclick = restartPlayer;

    function restartPlayer(event) {
      act("POST", "/api/system/restart-player", undefined, { button: event.currentTarget })
        .then(refreshAll);
    }

    $("btnLogs").onclick = function (event) {
      var node = event.currentTarget;
      var unit = $("logUnit").value;
      $("logBox").textContent = "loading";
      node.classList.add("is-busy");
      fetch("/api/logs?lines=200&unit=" + encodeURIComponent(unit))
        .then(function (response) { return response.text(); })
        .then(function (text) {
          $("logBox").textContent = text;
          $("logBox").scrollTop = $("logBox").scrollHeight;
        })
        .catch(function (error) { $("logBox").textContent = "could not read the journal: " + error; })
        .then(function () { node.classList.remove("is-busy"); });
    };

    $("btnReboot").onclick = function (event) {
      var node = event.currentTarget;
      confirmSheet({
        title: "Reboot the box",
        body: "Playback stops for about a minute and comes back on its own.",
        confirmLabel: "Reboot",
        tone: "warn"
      }).then(function (yes) {
        if (yes) { act("POST", "/api/system/reboot", undefined, { button: node }); }
      });
    };

    $("btnShutdown").onclick = function (event) {
      var node = event.currentTarget;
      confirmSheet({
        title: "Shut the box down",
        body: "The screen goes dark and somebody has to press the power button to bring it back.",
        confirmLabel: "Shut down"
      }).then(function (yes) {
        if (yes) { act("POST", "/api/system/shutdown", undefined, { button: node }); }
      });
    };

    $("btnSaveIdentity").onclick = function (event) {
      act("POST", "/api/config", {
        brand_name: $("brandName").value,
        auth_token: $("authToken").value
      }, { button: event.currentTarget }).then(function (data) {
        if (data && data.ok) {
          window.setTimeout(function () { window.location.reload(); }, 900);
        }
      });
    };

    $("btnImport").onclick = function () { $("importInput").click(); };

    $("importInput").addEventListener("change", function () {
      var file = this.files && this.files[0];
      this.value = "";
      if (!file) { return; }
      var reader = new FileReader();
      reader.onload = function () {
        fetch("/api/config/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: reader.result
        }).then(function (response) { return response.json(); })
          .then(function (data) {
            toast(data.message || "imported", data.ok ? "good" : "bad");
            if (data.ok) { window.setTimeout(function () { window.location.reload(); }, 900); }
          })
          .catch(function (error) { toast("import failed: " + error, "bad"); });
      };
      reader.readAsText(file);
    });

    $("btnReset").onclick = function (event) {
      var node = event.currentTarget;
      confirmSheet({
        title: "Reset settings to defaults",
        body: "Every setting goes back to the way it shipped. The video library, the network settings and the console port are left alone.",
        confirmLabel: "Reset",
        prompt: "RESET",
        promptLabel: "Type RESET to confirm"
      }).then(function (yes) {
        if (!yes) { return; }
        act("POST", "/api/system/factory-reset", { confirm: "RESET" }, { button: node })
          .then(function (data) {
            if (data && data.ok) {
              window.setTimeout(function () { window.location.reload(); }, 900);
            }
          });
      });
    };
  }

  /* ------------------------------------------------------------ boot */

  function refreshAll() {
    pollStatus();
    loadMedia();
    loadSystem();
  }

  function startPolling() {
    if (state.statusTimer) { return; }
    state.statusTimer = window.setInterval(pollStatus, POLL_MS);
  }

  function stopPolling() {
    window.clearInterval(state.statusTimer);
    state.statusTimer = null;
  }

  function start() {
    Array.prototype.forEach.call(document.querySelectorAll(".railbtn"), function (node) {
      node.onclick = function () { show(node.dataset.view); };
    });
    Array.prototype.forEach.call(document.querySelectorAll("[data-goto]"), function (node) {
      node.onclick = function () { show(node.dataset.goto); };
    });

    wireMonitor();
    wireMedia();
    wirePlayback();
    wireAudio();
    wireNetwork();
    wireStorage();
    wireSystem();

    show((window.location.hash || "#overview").slice(1));
    refreshAll();
    loadDevices(false);
    loadNetwork();
    startPolling();
    window.setInterval(loadSystem, 30000);

    document.addEventListener("visibilitychange", function () {
      if (document.hidden) {
        stopPolling();
      } else {
        refreshAll();
        startPolling();
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
}());
