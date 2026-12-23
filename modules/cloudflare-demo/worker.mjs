import project from './generated/project.mjs'
import { chat } from './advice.mjs'
import { feedback } from './feedback.mjs'
import { playback, readLatest, readWindow } from './replay.mjs'
import { json, Problem, readJson, timestamp } from './response.mjs'
import { forecast } from './weather.mjs'

const oneHour = 3600_000

function room(value) {
  if (value !== project.room) throw new Problem(404, 'missing', '此 Demo 提供客廳的實測資料。')
}

async function route(request, env, ctx, url, now) {
  const { pathname: path, searchParams: query } = url
  const { method } = request
  if (method === 'GET' && path === '/api/health') return json({ status: 'ok' })
  if (method === 'GET' && path === '/api/system/status') {
    return json({
      data_mode: 'real', agent_mode: 'template', model: null, events_since_hours: null,
      source_label: '室內歷史實測回放',
      replay: { source_start: project.first, source_end: project.last, featured_event_id: project.event.event_id },
    })
  }
  if (path === '/api/feedback' || path.startsWith('/api/feedback/')) {
    return feedback(request, env.DB, url, now)
  }
  if (method === 'GET' && path === '/api/events') {
    room(query.get('room_id'))
    return json([project.event])
  }
  if (method === 'GET' && path === '/api/events/' + project.event.event_id) return json(project.event)
  if (method === 'GET' && path === '/api/weather/forecast') {
    const location = query.get('location_id')
    if (!location) throw new Problem(422, 'invalid', '請提供目的地行政區。')
    return json(await forecast(env, ctx, url.origin, location, timestamp(query.get('target_time')), now))
  }

  if ((method === 'GET' && ['/api/indoor/latest', '/api/indoor/history'].includes(path)) ||
      (method === 'POST' && path === '/api/chat')) {
    // 全站共享一個歷史播放起點。重新部署或收到新訪客不會重設進度。
    const epoch = Date.parse(env.REPLAY_EPOCH)
    if (!Number.isFinite(epoch) || epoch > now) {
      throw new Problem(503, 'upstream_error', '部署設定缺少有效回放起點。')
    }
    const clock = playback(now, epoch)
    if (method === 'POST') {
      const body = await readJson(request)
      room(body.room_id)
      return json(await chat(env, ctx, url.origin, body, clock, now))
    }
    room(query.get('room_id'))
    if (path.endsWith('/latest')) {
      const item = await readLatest(env.DB, clock, now)
      if (!item) throw new Problem(404, 'missing', '查無室內量測。')
      return json(item)
    }
    const to = query.has('to') ? timestamp(query.get('to')) : now + 1
    const from = query.has('from') ? timestamp(query.get('from')) : to - oneHour
    if (to <= from || to - from > oneHour) {
      throw new Problem(422, 'invalid', '公開回放限定每次查詢一小時內的量測。')
    }
    return json(await readWindow(env.DB, clock, now, from, to))
  }
  throw new Problem(404, 'missing', '查無此端點。')
}

export default {
  async fetch(request, env, ctx) {
    try {
      return await route(request, env, ctx, new URL(request.url), Date.now())
    } catch (err) {
      if (err instanceof Problem) return json({ error: { code: err.code, message: err.message } }, err.status)
      // 僅記錄固定訊息，避免把上游 URL、訪客 Cookie 或請求內容寫進應用日誌。
      console.error('demo_request_failed')
      return json({ error: { code: 'upstream_error', message: '展示服務暫時無法完成查詢。' } }, 503)
    }
  },
}
