import project from './generated/project.mjs'
import { json, Problem, readJson, timestamp } from './response.mjs'

const cookieName = '__Host-aiot-demo'
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/
const labels = new Set(['ac', 'dehumidifier', 'window', 'mixed', 'none', 'other'])

function visitor(request) {
  const cookie = request.headers.get('Cookie')?.split(';').map(x => x.trim()).find(
    x => x.startsWith(cookieName + '=')
  )?.slice(cookieName.length + 1)
  if (uuid.test(cookie ?? '')) return { id: cookie, header: {} }
  // Cookie 是瀏覽器存取憑證。前端收到的 feedback_id 只是另一個隨機識別碼。
  const id = crypto.randomUUID()
  return {
    id,
    header: {
      'Set-Cookie': `${cookieName}=${id}; Path=/; Max-Age=2592000; HttpOnly; Secure; SameSite=Strict`,
    },
  }
}

const queryLatest = `
  SELECT i.feedback_id, i.event_id, i.asked_at, i.expires_at, v.feedback_version,
         v.status, v.replied_at, v.operation_at, v.operation_label, v.updated_at
  FROM demo_inquiries i JOIN demo_feedback_versions v USING (feedback_id)
`

async function getLatest(db, owner, field, value) {
  // SQL 欄位由呼叫端固定，訪客及 URL 的值全部使用參數繫結。
  return db.prepare(queryLatest + ` WHERE i.owner = ? AND i.${field} = ?
    ORDER BY v.feedback_version DESC LIMIT 1`).bind(owner, value).first()
}

async function insertRevision(db, current, changes) {
  const result = await db.prepare(`
    INSERT OR IGNORE INTO demo_feedback_versions VALUES (?, ?, ?, ?, ?, ?, ?)
  `).bind(current.feedback_id, current.feedback_version + 1, changes.status,
    changes.replied_at, changes.operation_at, changes.operation_label, changes.updated_at).run()
  return result.meta.changes === 1
}

async function expire(db, owner, current, time) {
  if (current?.status !== 'pending' || current.expires_at > time) return current
  // 同一版本只能成功插入一次。另一個請求先完成時，重新讀取最新版本。
  await insertRevision(db, current, { ...current, status: 'expired', updated_at: time })
  return getLatest(db, owner, 'feedback_id', current.feedback_id)
}

async function start(db, owner, body, time) {
  if (body.event_id !== project.event.event_id) throw new Problem(404, 'missing', '查無此事件。')
  const expires = new Date(Date.parse(time) + 15 * 60_000).toISOString()
  const id = crypto.randomUUID()
  // 在一次交易內建立詢問和第一版。並行發問或重送會回同一筆詢問。
  await db.batch([
    db.prepare('INSERT OR IGNORE INTO demo_inquiries VALUES (?, ?, ?, ?, ?)')
      .bind(owner, body.event_id, id, time, expires),
    db.prepare(`INSERT INTO demo_feedback_versions
      SELECT feedback_id, 1, 'pending', NULL, NULL, NULL, asked_at
      FROM demo_inquiries WHERE owner = ? AND event_id = ? AND feedback_id = ?`)
      .bind(owner, body.event_id, id),
  ])
  return expire(db, owner, await getLatest(db, owner, 'event_id', body.event_id), time)
}

async function reply(db, owner, current, body, time) {
  const operation = body.operation_label ?? null
  const actual = body.operation_at == null ? null : timestamp(body.operation_at)
  const replied = timestamp(body.replied_at)
  const version = body.feedback_version
  if (!Number.isSafeInteger(version) || version < 1 ||
      !['confirmed', 'uncertain'].includes(body.status) ||
      (body.status === 'confirmed' ? !labels.has(operation) : operation !== null) ||
      (actual !== null && (operation === null || operation === 'none' || actual > replied)) ||
      replied < Date.parse(current.asked_at)) {
    throw new Problem(422, 'invalid', '請檢查回覆版本、分類與時間。')
  }
  const changes = {
    status: body.status,
    replied_at: new Date(replied).toISOString(),
    operation_at: actual === null ? null : new Date(actual).toISOString(),
    operation_label: operation,
  }

  const gap = current.feedback_version - version
  const matching = Object.keys(changes).every(key => current[key] === changes[key])
  if (matching && (gap === 0 || gap === 1)) return current
  if (matching && gap === 2) {
    const prev = await db.prepare('SELECT status FROM demo_feedback_versions WHERE feedback_id = ? AND feedback_version = ?')
      .bind(current.feedback_id, current.feedback_version - 1).first()
    if (prev?.status === 'expired') return current
  }
  const allowed = gap === 0 || (gap === 1 && current.status === 'expired')
  if (allowed && await insertRevision(db, current, { ...changes, updated_at: time })) {
    return { ...current, ...changes, updated_at: time, feedback_version: current.feedback_version + 1 }
  }
  // 若相同的回覆已由另一個請求寫入，回傳其結果。不同內容必須重新查對版本。
  const saved = await getLatest(db, owner, 'feedback_id', current.feedback_id)
  if (allowed && saved?.feedback_version === current.feedback_version + 1 &&
      Object.keys(changes).every(key => saved[key] === changes[key])) return saved
  throw new Problem(409, 'version_conflict', '回覆已有新版本，請重新查詢後更正。')
}

export async function feedback(request, db, url, now) {
  const { id, header } = visitor(request)
  const time = new Date(now).toISOString()
  const { method } = request
  if (method === 'POST' || method === 'PUT') {
    if (request.headers.get('Origin') !== url.origin) {
      throw new Problem(403, 'invalid', '請從本站操作事件回覆。')
    }
  }
  if (url.pathname === '/api/feedback') {
    if (method === 'POST') {
      return json(await start(db, id, await readJson(request), time), 201, header)
    }
    if (method === 'GET') {
      const event = url.searchParams.get('event_id')
      const item = event === project.event.event_id
        ? await expire(db, id, await getLatest(db, id, 'event_id', event), time) : null
      return json(item ? [item] : [], 200, header)
    }
  }
  const [, fid, revisions] = url.pathname.match(/^\/api\/feedback\/([a-f0-9-]+)(\/history)?$/) ?? []
  if (!uuid.test(fid ?? '') || !(method === 'GET' || (method === 'PUT' && !revisions))) {
    throw new Problem(404, 'missing', '查無此端點。')
  }
  const item = await expire(db, id, await getLatest(db, id, 'feedback_id', fid), time)
  if (!item) throw new Problem(404, 'missing', '查無此詢問。')
  if (method === 'PUT') return json(await reply(db, id, item, await readJson(request), time), 200, header)
  if (!revisions) return json(item, 200, header)
  const versions = await db.prepare(queryLatest + ' WHERE i.owner = ? AND i.feedback_id = ? ORDER BY v.feedback_version')
    .bind(id, fid).all()
  return json(versions.results, 200, header)
}
