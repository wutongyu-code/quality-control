/* offline_queue.js — robot_qc 8000 离线优先标注队列（原生 IndexedDB，零依赖）
 * 设计见 offline_first_qc_design.md（v0.2，已拍板）。
 * 全局 QCQueue：
 *   enqueue(item)   item = {doc, collection_id, episode_id, label, note, version}
 *   drain()         批量回写 /api/annotations/upsert，成功删队列、冲突留队列
 *   onState(fn)     状态变化回调 fn({online, pending})
 *   refresh()       主动上报一次状态
 */
const QCQueue = (function () {
  const DB = 'qc_offline', STORE = 'queue';
  let dbp = null;
  function open() {
    if (!dbp) dbp = new Promise((res, rej) => {
      const r = indexedDB.open(DB, 1);
      r.onupgradeneeded = e => {
        const db = e.target.result;
        if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE, { keyPath: 'key' });
      };
      r.onsuccess = e => res(e.target.result);
      r.onerror = () => rej(r.error);
    });
    return dbp;
  }
  function tx(mode) {
    return open().then(db => new Promise((res, rej) => {
      const t = db.transaction(STORE, mode);
      t.oncomplete = () => res();
      t.onerror = () => rej(t.error);
      res(t.objectStore(STORE));
    }));
  }
  async function enqueue(item) {
    item.key = item.doc + '::' + item.episode_id;
    const s = await tx('readwrite');
    return new Promise((res, rej) => {
      const r = s.put(item);
      r.onsuccess = () => res();
      r.onerror = () => rej(r.error);
    });
  }
  async function dequeue(key) {
    const s = await tx('readwrite');
    return new Promise((res, rej) => {
      const r = s.delete(key);
      r.onsuccess = () => res();
      r.onerror = () => rej(r.error);
    });
  }
  async function all() {
    const s = await tx('readonly');
    return new Promise((res, rej) => {
      const r = s.getAll();
      r.onsuccess = () => res(r.result || []);
      r.onerror = () => rej(r.error);
    });
  }
  async function count() { return (await all()).length; }

  let onStateCb = null, onConflictsCb = null;
  async function emit() {
    if (onStateCb) { try { onStateCb({ online: navigator.onLine, pending: await count() }); } catch (e) {} }
  }
  async function drain(silent) {
    const items = await all();
    if (!items.length) return { synced: {}, conflicts: {} };
    const body = { items: items.map(it => ({
      doc: it.doc, collection_id: it.collection_id, episode_id: it.episode_id,
      label: it.label, note: it.note, version: it.version
    })) };
    let data;
    try {
      const r = await fetch('/api/annotations/upsert', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
      });
      data = await r.json();
    } catch (e) { await emit(); return { synced: {}, conflicts: {}, error: 'network' }; }

    const synced = {}, conflicts = {};
    (data.synced || []).forEach(s => { synced[s.episode_id] = s.version; });
    (data.conflicts || []).forEach(c => {
      const it = items.find(i => i.episode_id === c.episode_id);
      // 把本地（队列）侧的值一并带回，供前端双值面板做人工核对
      conflicts[c.episode_id] = Object.assign({
        key: it ? it.key : null,
        doc: it ? it.doc : null,
        collection_id: it ? it.collection_id : null,
        local_label: it ? it.label : null,
        local_note: it ? it.note : null,
        local_version: it ? it.version : null
      }, c);
    });
    // 异步回放（非 silent）碰到冲突 → 通知前端弹双值核对面板；
    // saveEpisodeMeta 的同步 drain 走 silent，避免与 cb 内的 alert 双弹。
    const conflictList = Object.values(conflicts);
    if (conflictList.length && !silent && onConflictsCb) { try { onConflictsCb(conflictList); } catch (e) {} }
    for (const it of items) if (synced[it.episode_id] != null) await dequeue(it.key);
    await emit();
    return { synced, conflicts, error: data.error || null };
  }

  window.addEventListener('online', () => drain().then(emit));
  setInterval(() => { if (navigator.onLine) drain().then(emit); }, 15000);
  setTimeout(emit, 500);

  return {
    enqueue, dequeue, all, count, drain,
    set onState(fn) { onStateCb = fn; },
    set onConflicts(fn) { onConflictsCb = fn; },
    refresh: emit
  };
})();
