// Read-only. A receipt can be followed after the submit response is lost or the page reloads.
(() => {
  const panel = document.getElementById('operationReceipts');
  if (!panel) return;
  const key = 'trade.pending-receipts.v1';
  const pending = new Set();
  const rows = new Map();
  function save() {
    try { sessionStorage.setItem(key, JSON.stringify([...pending])); } catch (_) {}
  }
  function render(id, text) {
    if (!rows.has(id)) {
      const el = document.createElement('p');
      rows.set(id, el);
      panel.appendChild(el);
    }
    rows.get(id).textContent = `Operation ${id}: ${text}`;
  }
  async function poll(id) {
    try {
      const response = await fetch('/api/operations/' + encodeURIComponent(id), {
        credentials: 'same-origin', cache: 'no-store', method: 'GET'
      });
      if (response.status === 401) return; // Later authenticated reload resumes this ID.
      const row = await response.json();
      if (row.available === false) { pending.delete(id); save(); return; } // Local desk.
      const state = response.ok && row.operation_id === id ? row.state : 'unknown';
      const event = (row.events || []).slice().reverse().find(e => e.placed != null && e.total != null);
      const progress = event ? ` — ${event.placed}/${event.total} placed` : '';
      const counts = row.result?.ladder || row.result?.cancel_group;
      const accepted = counts?.accepted_child_count ?? counts?.cancelled_order_count;
      const total = counts?.requested_order_count ?? counts?.targeted_order_count;
      const reported = accepted != null && total != null ? ` — ${accepted}/${total} reported` : '';
      const detail = counts?.partial ? ' (partial)' : '';
      const volume = event?.confirmed_volume ?? event?.accepted_volume;
      const verification = event?.confirm_label && volume != null ? ` — ${event.confirm_label}: ${volume}` : '';
      const final = ['complete', 'partial', 'rejected', 'reconciled_accepted', 'reconciled_rejected'].includes(state);
      render(id, `${state}${detail}${reported}${progress}${verification}${final ? '' : ' — do not resubmit'}`);
      if (final) { pending.delete(id); save(); return; }
    } catch (_) { render(id, 'Status unavailable — do not resubmit'); }
    setTimeout(() => poll(id), 1500);
  }
  function watch(id) {
    if (typeof id !== 'string' || !id || pending.has(id)) return;
    pending.add(id); save(); poll(id);
  }
  window.tradeReceipts = {watch};
  try { JSON.parse(sessionStorage.getItem(key) || '[]').forEach(watch); } catch (_) {}
})();
