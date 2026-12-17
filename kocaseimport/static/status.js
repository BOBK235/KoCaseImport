(() => {
  const {status, version} = document.currentScript.dataset;
  let delay = 4000, timer, busy = false;
  function schedule() {
    clearTimeout(timer);
    if (!document.hidden) timer = setTimeout(poll, delay + Math.random() * 1000);
  }
  async function poll() {
    if (document.hidden || busy) return;
    busy = true;
    try {
      const r = await fetch(status, {cache: 'no-store', signal: AbortSignal.timeout(12000)});
      if ([401, 403, 404].includes(r.status)) return location.reload();
      if (r.ok && (await r.json()).version !== version) return location.reload();
      const pause = Number(r.headers.get('Retry-After')) * 1000;
      delay = Math.max(pause || 0, Math.min(30000, delay * 1.5));
    } catch { delay = 30000; }
    finally { busy = false; }
    schedule();
  }
  document.addEventListener('visibilitychange', schedule);
  schedule();
})();
