import project from './generated/project.mjs'
import { forecast } from './weather.mjs'
import { Problem, timestamp } from './response.mjs'
import { readLatest, readWindow } from './replay.mjs'

const rules = project.rules
const threshold = id => rules[id].threshold
const hours = { 上午: 9, 早上: 9, 中午: 12, 下午: 15, 晚上: 19 }
const hour = 3600_000
const day = 24 * hour
const district = /[臺新桃基竹苗彰南雲嘉屏宜花澎金連高][\u4e00-\u9fff]{1,2}?[市縣][\u4e00-\u9fff]{1,4}?[區鄉鎮市]/

function identify(question) {
  if (/[曬晒晾](?:乾|衣|被|毛巾)|衣服.{0,8}[曬晒晾]/.test(question)) return 'laundry'
  if (/候選事件|待確認事件|待回覆|待回饋|事件/.test(question)) return 'events'
  if (/設備狀態|(?:冷氣|除濕機|窗戶|設備)(?:現在|目前)?還?(?:狀態|有沒有開|有開|已開啟|開著|關了|是否開啟)/.test(question)) return 'state'
  if (/外出|出門|帶(?:雨)?傘|天氣|下雨|降雨|氣象|戶外(?:溫度|濕度|氣溫)/.test(question) ||
      (question.includes('去') && district.test(question))) return 'outing'
  return /除濕|冷氣|濕度|溫度|開窗|室內|房間/.test(question) ? 'indoor' : 'unknown'
}

function resolve(body, question, now) {
  const location = district.exec(question)?.[0] ?? body.location_id
  const selected = body.target_time == null ? null : timestamp(body.target_time)
  const period = Object.keys(hours).find(word => question.includes(word))
  if (!period && /現在|此刻/.test(question)) return { location, target: now }
  const tomorrow = question.includes('明天')
  const relative = tomorrow || question.includes('今天')
  const basis = relative ? now : selected ?? now
  const taipeiDay = Math.floor((basis + 8 * hour) / day) * day - 8 * hour
  const targetDay = taipeiDay + (tomorrow ? day : 0)
  if (period) return { location, target: targetDay + hours[period] * hour }
  if (relative && selected !== null) {
    const selectedOffset = ((selected + 8 * hour) % day + day) % day
    return { location, target: targetDay + selectedOffset }
  }
  return { location, target: relative ? null : selected }
}

function evidence(source, detail, at = null, until = null) {
  return { source, detail, at, until }
}

function conditions(intent, indoor, weather, trend, answer) {
  const texts = []
  function addEvidence(id) {
    const rule = rules[id]
    const values = Object.entries(rule.threshold).map(([key, value]) => key + '=' + value).join('、')
    answer.evidence.push(evidence(`B 規則 ${id}（${project.ruleVersion}）`, `${rule.title}。門檻 ${values}。依據 ${rule.source}。`))
  }
  function fire(id, text) {
    texts.push(text)
    answer.rule_ids.push(id)
    answer.limitations.push(rules[id].limitation)
    addEvidence(id)
  }
  const rh = indoor?.relative_humidity_pct
  const pop = weather?.precipitation_probability_pct
  if (intent === 'indoor') {
    const t = indoor.temperature_c
    if (rh >= threshold('DK-01').relative_humidity_pct) {
      fire('DK-01', `室內濕度 ${rh.toFixed(0)}%，達 60% 參考值，可考慮使用除濕機或加強通風。目前無法確認除濕機狀態。`)
    }
    if (t >= threshold('DK-03').temperature_c) {
      fire('DK-03', `室內溫度 ${t.toFixed(1)} °C，若覺得悶熱可考慮使用冷氣或電扇。`)
    }
    const rising = threshold('DK-02')
    if (trend && trend.temperature >= rising.temperature_delta_c && trend.humidity <= rising.relative_humidity_delta_pct_points) {
      fire('DK-02', '近期溫度上升、相對濕度下降，可能和升溫有關。除濕機是否開啟仍待確認。')
    }
    if (!texts.length) {
      texts.push('目前室內溫濕度未達提醒門檻，可以維持現有設定。')
      addEvidence('DK-01')
    }
  }
  if (intent === 'outing') {
    const temp = weather.temperature_c
    if (pop === null) answer.limitations.push('這個時段沒有降雨機率預報。')
    else if (pop >= threshold('DK-04').pop_pct_high) fire('DK-04', `降雨機率 ${pop}%，建議帶傘並預留交通時間，或改排室內行程。`)
    else if (pop >= threshold('DK-04').pop_pct) fire('DK-04', `降雨機率 ${pop}%，建議攜帶折傘。`)
    if (temp !== null && temp >= threshold('DK-06').temperature_c_hot) fire('DK-06', `預報約 ${temp} °C，注意防曬與補水。`)
    else if (temp !== null && temp <= threshold('DK-06').temperature_c_cold) fire('DK-06', `預報約 ${temp} °C，建議帶外套。`)
    if (!texts.length) {
      texts.push('現有預報數值未達外出提醒門檻。')
      addEvidence('DK-04')
    }
  }
  if (intent === 'laundry') {
    if (pop === null) answer.limitations.push('缺少降雨機率，戶外曬衣條件未知。')
    else fire('DK-04', `曬衣時段降雨機率 ${pop}%。` + (
      pop >= threshold('DK-04').pop_pct ? '建議改為室內晾衣。' : '戶外曬衣可列入選項。'
    ))
    fire('DK-05', `室內濕度 ${rh.toFixed(0)}%。` + (
      rh >= threshold('DK-05').relative_humidity_pct
        ? '室內晾衣建議搭配除濕機或通風。' : '室內晾衣條件尚可，保持通風。'
    ))
    if (weather.relative_humidity_pct !== null) texts.push(`預報戶外相對濕度約 ${weather.relative_humidity_pct}%。`)
  }
  return texts.join(' ')
}

function readTrend(rows, at) {
  // 沿用 B 的有效範圍、兩分鐘缺口與至少半個視窗的判斷。
  const valid = rows.filter(row => row.quality_flag === 'ok' && row.temperature_c !== null &&
    row.relative_humidity_pct !== null && row.temperature_c >= -10 && row.temperature_c <= 60 &&
    row.relative_humidity_pct >= 0 && row.relative_humidity_pct <= 100)
  if (valid.length < 3) return null
  const last = valid.at(-1)
  const lastAt = Date.parse(last.measured_at)
  if (at - lastAt > 30 * 60_000) return null
  let start = valid.length - 1
  while (start > 0 && lastAt - Date.parse(valid[start - 1].measured_at) <= 30 * 60_000 &&
      Date.parse(valid[start].measured_at) - Date.parse(valid[start - 1].measured_at) <= 120_000) start--
  const first = valid[start]
  if (valid.length - start < 3 || lastAt - Date.parse(first.measured_at) < 15 * 60_000) return null
  return {
    first: first.measured_at, last: last.measured_at,
    temperature: Number((last.temperature_c - first.temperature_c).toFixed(2)),
    humidity: Number((last.relative_humidity_pct - first.relative_humidity_pct).toFixed(2)),
  }
}

export async function chat(env, ctx, origin, body, clock, now) {
  if (typeof body.message !== 'string' || body.message.length > 600 || !body.message.trim()) {
    throw new Problem(422, 'invalid', '請輸入 600 字以內的問題。')
  }
  const question = body.message.replaceAll('台', '臺').replace(/[\s，,。！？!?]+/g, '')
  const intent = identify(question)
  const result = {
    intent, answer: '', status: 'ok', evidence: [], limitations: [], tools_used: [],
    rule_ids: [], rule_version: null, agent_mode: 'template', agent_error: null, data_mode: 'real', latency_ms: 0,
  }
  function finish(message, status = 'ok') {
    return { ...result, answer: message, status, latency_ms: Date.now() - now }
  }
  async function tool(name, fn) {
    const start = Date.now()
    let status = 'ok'
    try {
      const value = await fn()
      status = value?.status ?? (value ? 'ok' : 'missing')
      return value
    } catch (err) {
      status = err instanceof Problem ? err.code : 'upstream_error'
      throw err
    } finally {
      result.tools_used.push({ name, status, latency_ms: Date.now() - start })
    }
  }

  if (intent === 'unknown') return finish('請描述室內設備、外出、曬衣或事件回饋的需求。', 'clarify')
  if (intent === 'state') return finish('展示資料沒有確認設備目前的狀態。', 'missing')
  if (intent === 'events') {
    const event = project.event
    result.tools_used.push({ name: 'get_pending_events', status: 'ok', latency_ms: 0 })
    result.evidence.push(evidence('B 歷史實測事件', event.event_id, event.start_at, event.end_at))
    return finish('畫面有一筆歷史實測事件可練習詢問與回覆。')
  }
  const useWeather = intent !== 'indoor'
  const useIndoor = intent !== 'outing'
  const { location, target } = resolve(body, question, now)
  if (useWeather && (typeof location !== 'string' || target === null)) {
    return finish('請提供目的地行政區及時段，例如臺中市西區、明天下午。', 'clarify')
  }
  result.rule_version = project.ruleVersion
  let indoor, outdoor, trend
  if (useIndoor) {
    indoor = await tool('get_indoor_readings', () => readLatest(env.DB, clock, now))
    if (!indoor) return finish('沒有室內量測可用。', 'missing')
    result.evidence.push(evidence('室內歷史實測回放', `溫度 ${indoor.temperature_c ?? '未提供'} °C、相對濕度 ${indoor.relative_humidity_pct ?? '未提供'}%。`, indoor.measured_at))
    if (indoor.quality_flag === 'invalid_range' || (indoor.relative_humidity_pct !== null &&
        (indoor.relative_humidity_pct < 0 || indoor.relative_humidity_pct > 100))) return finish('室內讀值超出範圍。', 'invalid')
    if (indoor.quality_flag === 'missing' || indoor.temperature_c === null || indoor.relative_humidity_pct === null) {
      return finish('室內讀值缺少溫度或濕度。', 'missing')
    }
    if (indoor.is_stale) return finish('目前回放視窗有量測缺口，請稍後更新。', 'stale')
    const at = Date.parse(indoor.measured_at)
    const rows = await readWindow(env.DB, clock, now, at - 32 * 60_000, at + 1000)
    trend = readTrend(rows, at)
    if (trend) result.evidence.push(evidence('B 室內趨勢', `溫度變化 ${trend.temperature.toFixed(2)} °C、濕度變化 ${trend.humidity.toFixed(2)} 個百分點。`, trend.first, trend.last))
    else result.limitations.push('近 30 分鐘的連續量測不足，無法判斷趨勢。')
  }
  if (useWeather) {
    try {
      outdoor = await tool('get_weather_forecast', () => forecast(env, ctx, origin, location, target, now))
    } catch (err) {
      if (!(err instanceof Problem)) throw err
      return finish(err.message, err.code)
    }
    if (outdoor.status !== 'ok') return finish('預報涵蓋時段內缺少可用數值。', outdoor.status)
    result.evidence.push(evidence(outdoor.source, `${outdoor.district}。氣溫 ${outdoor.temperature_c ?? '未提供'} °C、降雨機率 ${outdoor.precipitation_probability_pct ?? '未提供'}%、相對濕度 ${outdoor.relative_humidity_pct ?? '未提供'}%。預報取得時間 ${outdoor.fetched_at}。`, outdoor.valid_from, outdoor.valid_to))
  }
  result.tools_used.push({ name: 'get_lifestyle_advice', status: 'ok', latency_ms: 0 })
  return finish(conditions(intent, indoor, outdoor, trend, result))
}
