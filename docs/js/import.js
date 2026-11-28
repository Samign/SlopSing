/* Import: add your own songs from the browser and prepare them (needs tools/server.py running) */
(() => {
  const AUD = /\.(mp3|m4a|aac|ogg|opus|wav|flac)$/i, card = $("#imp"), logEl = $("#iLog");
  let busy = false, server = null;
  const say = t => { logEl.textContent = t };
  const clean = s => s.replace(/[<>:"/\\|?*\x00-\x1f]/g, "").replace(/\s+/g, " ").trim();
  const ext = f => (f.name.match(/\.[^.]+$/) || [""])[0].toLowerCase();
  const isChart = t => /^#(TITLE|BPM):/mi.test(t) && /^[:*FRG]\s*-?\d+\s+\d+\s+-?\d+/m.test(t);

  async function init() {
    try { const r = await fetch("api/status", { cache: "no-store" }); if (r.ok) server = await r.json() } catch (e) { }
    if (!server) {
      card.querySelectorAll("input,button").forEach(x => x.disabled = true);
      say("Importing needs the local server. Start the app with:  python tools/server.py  and open http://localhost:8000");
      document.querySelector('.tab[data-t="kar"]').hidden = false;
      return;
    }
    if (!server.installed) say("Preparation tools are not installed yet: pip install -r tools/requirements.txt");
    else say(server.usdb ? "Ready. Hand-made charts will be looked up on USDB automatically."
      : "Ready. Tip: set USDB_USER and USDB_PASS before starting the server to use hand-made charts from USDB when they exist.");
  }

  /* Prefill artist and title from a chart (most reliable) or from an "Artist - Title" file name. */
  $("#iFiles").onchange = async () => {
    const fs = [...$("#iFiles").files];
    for (const f of fs) if (ext(f) === ".txt") {
      const t = await f.text(), a = t.match(/^#ARTIST:(.*)$/mi), ti = t.match(/^#TITLE:(.*)$/mi);
      if (isChart(t) && ti) { $("#iArtist").value = a ? a[1].trim() : ""; $("#iTitle").value = ti[1].trim(); return }
    }
    const au = fs.find(f => AUD.test(f.name)); if (!au) return;
    const m = au.name.replace(AUD, "").split(/\s[-–]\s/);
    if (m.length > 1) { $("#iArtist").value = m[0].trim(); $("#iTitle").value = m.slice(1).join(" - ").trim() }
    else if (!$("#iTitle").value) $("#iTitle").value = m[0].trim();
  };

  async function upload(file, name) {
    const put = ow => fetch(`api/upload?name=${encodeURIComponent(name)}${ow ? "&overwrite=1" : ""}`, { method: "PUT", body: file });
    let r = await put(false);
    if (r.status === 409) { if (!confirm(`${name} already exists. Replace it?`)) return false; r = await put(true) }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `Upload failed (${r.status})`);
    return true;
  }

  async function run(song, opts) {
    const r = await fetch("api/prepare", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ song, ...opts }) });
    const j = await r.json(); if (!r.ok) throw new Error(j.error || "Could not start preparation");
    for (; ;) {
      await new Promise(res => setTimeout(res, 1500));
      const s = await (await fetch(`api/jobs/${j.job}`, { cache: "no-store" })).json();
      say((s.state === "queued" ? "Waiting for another song to finish…\n" : "") + s.log.slice(-14).join("\n"));
      if (s.state === "done" || s.state === "failed") return s.state === "done";
    }
  }

  async function go(fn) {
    if (busy) return; busy = true; card.classList.add("busy");
    $("#iGo").disabled = $("#iRedo").disabled = true;
    try { await fn() } catch (e) { say("Error: " + e.message) }
    busy = false; card.classList.remove("busy"); $("#iGo").disabled = $("#iRedo").disabled = false;
  }

  $("#iGo").onclick = () => go(async () => {
    const fs = [...$("#iFiles").files], au = fs.find(f => AUD.test(f.name));
    if (!au) { say("Pick an audio file (mp3, m4a, wav, flac, ogg…). You can add an UltraStar .txt, .lrc or .mid with it."); return }
    const artist = clean($("#iArtist").value), title = clean($("#iTitle").value);
    if (!title) { say("Enter the song title (and artist) so lyrics and notes can be found."); return }
    const song = artist ? `${artist} - ${title}` : title;
    say(`Uploading ${au.name}…`);
    if (!(await upload(au, song + ext(au)))) { say("Cancelled."); return }
    for (const f of fs) {
      const x = ext(f);
      if (x === ".txt") { if (isChart(await f.text())) await upload(f, song + ".txt"); else say(`${f.name} is not an UltraStar chart; skipped.`) }
      else if (x === ".lrc" || x === ".mid" || x === ".midi") await upload(f, song + x);
    }
    say("Preparing… separating the vocals takes a few minutes per song on a CPU.");
    const ok = await run(song, {});
    await loadLibrary(song);
    if (ok) setMsg(`${song} is ready. Press Start song.`);
  });

  $("#iRedo").onclick = () => go(async () => {
    const v = $("#ksong").value; if (!v || !LIB[v]) { say("Pick a song first."); return }
    const song = LIB[v].title;
    say(`Rebuilding notes for ${song}…`);
    const ok = await run(song, { redo_notes: true });
    await loadLibrary(song);
    if (ok) setMsg(`Notes for ${song} rebuilt.`);
  });

  init();
})();
