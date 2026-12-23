import project from './generated/project.mjs'
import { Problem } from './response.mjs'

const missing = message => new Problem(404, 'missing', message)
const unavailable = () => new Problem(502, 'upstream_error', '目前無法取得中央氣象署預報。')
const array = value => Array.isArray(value) ? value : value == null ? [] : [value]
const get = (value, pascal, camel) => value?.[pascal] ?? value?.[camel]
const parse = text => typeof text === 'string'
  ? Date.parse(/(?:Z|[+-]\d{2}:\d{2})$/.test(text) ? text : text.replace(' ', 'T') + '+08:00') : NaN
const fields = new Set(['Temperature', 'RelativeHumidity', 'ProbabilityOfPrecipitation', 'Weather'])
const popField = 'ProbabilityOfPrecipitation'
const ttl = 30 * 60_000

function number(value) {
  if (!['string', 'number'].includes(typeof value) ||
      ['', '-', '--', '-99', '-999'].includes(String(value).trim())) return null
  const n = Number(value)
  return Number.isFinite(n) ? n : null
}

export function normalize(payload, county, district) {
  const records = payload?.records
  for (const group of array(get(records, 'Locations', 'locations'))) {
    const reported = get(group, 'LocationsName', 'locationsName')
    if (reported?.replaceAll('台', '臺') !== county) continue
    const loc = array(get(group, 'Location', 'location')).find(
      x => get(x, 'LocationName', 'locationName') === district
    )
    if (!loc) continue
    const slots = []
    for (const element of array(get(loc, 'WeatherElement', 'weatherElement'))) {
      for (const row of array(get(element, 'Time', 'time'))) {
        const point = get(row, 'DataTime', 'dataTime')
        const start = parse(get(row, 'StartTime', 'startTime') ?? point)
        const end = parse(get(row, 'EndTime', 'endTime') ?? point)
        if (!Number.isFinite(start) || !Number.isFinite(end)) continue
        for (const item of array(get(row, 'ElementValue', 'elementValue'))) {
          for (const [field, raw] of Object.entries(item ?? {})) {
            if (!fields.has(field)) continue
            const value = field === 'Weather' ? String(raw) : number(raw)
            if (value !== null) slots.push({ field, start, end, value })
          }
        }
      }
    }
    if (!slots.length) throw unavailable()
    const issued = parse(get(records, 'IssueTime', 'issueTime'))
    return { slots, published_at: Number.isFinite(issued) ? new Date(issued).toISOString() : null }
  }
  throw missing('氣象署資料集中查無此行政區。')
}

export function toForecast(location, target, dataset, data) {
  const intervals = data.slots.filter(s => s.start <= target && target < s.end)
  const rain = intervals.find(s => s.field === popField)
  const frame = rain ?? intervals[0]
  if (!frame) throw missing('目標時間超出預報涵蓋時段。')
  function average(rows) {
    return Math.round(rows.reduce((sum, s) => sum + s.value, 0) / rows.length * 10) / 10
  }
  function sample(field) {
    const points = data.slots.filter(s => s.field === field && s.start === s.end)
    const inFrame = points.filter(s => frame.start <= s.start && s.start < frame.end)
    if (inFrame.length) return average(inFrame)
    // 既有 B 規則容許 90 分鐘內最近的點。沒有點資料時取涵蓋目標的區間值。
    points.sort((a, b) => Math.abs(a.start - target) - Math.abs(b.start - target))
    if (points[0] && Math.abs(points[0].start - target) <= 90 * 60_000) return points[0].value
    const values = intervals.filter(s => s.field === field)
    return values.length ? average(values) : null
  }
  const t = sample('Temperature')
  const rh = sample('RelativeHumidity')
  return {
    location_id: location, district: location.replaceAll('台', '臺'), dataset_id: dataset,
    fetched_at: data.fetched_at, published_at: data.published_at,
    valid_from: new Date(frame.start).toISOString(), valid_to: new Date(frame.end).toISOString(),
    temperature_c: t, relative_humidity_pct: rh, precipitation_probability_pct: rain?.value ?? null,
    status: t === null && rh === null && !rain ? 'missing' : 'ok',
    source: `中央氣象署 ${dataset} 鄉鎮天氣預報`,
  }
}

export async function forecast(env, ctx, origin, location, target, now) {
  const name = location.replaceAll('台', '臺').trim()
  const county = name.slice(0, 3)
  const district = name.slice(3)
  const datasets = project.countyDatasets
  if (!Object.hasOwn(datasets, county) || !/^[\u4e00-\u9fff]{1,5}[區鄉鎮市]$/.test(district)) {
    throw missing('請提供有效的縣市及行政區，例如臺中市西區。')
  }
  if (target < now - 3 * 3600_000 || target > now + 3 * 86400_000) {
    throw missing('請選擇目前至未來三天內的預報時間。')
  }
  if (!env.CWA_API_KEY) throw unavailable()

  const dataset = datasets[county]
  const cacheKey = new Request(`${origin}/__weather_cache/${dataset}/${encodeURIComponent(district)}`)
  const cached = await caches.default.match(cacheKey)
  if (cached) {
    const data = await cached.json()
    if (now - Date.parse(data.fetched_at) < ttl) return toForecast(location, target, dataset, data)
  }

  const upstream = new URL('https://opendata.cwa.gov.tw/api/v1/rest/datastore/' + dataset)
  upstream.searchParams.set('format', 'JSON')
  upstream.searchParams.set('LocationName', district)
  upstream.searchParams.set('ElementName', '溫度,相對濕度,3小時降雨機率,天氣現象')
  // 金鑰從 Worker secret 放進 header，讓 URL、快取鍵與錯誤訊息都不含金鑰。
  let response
  try {
    response = await fetch(upstream, {
      headers: { Authorization: env.CWA_API_KEY, Accept: 'application/json' },
      redirect: 'error', signal: AbortSignal.timeout(6000),
    })
  } catch {
    throw unavailable()
  }
  if (!response.ok) throw unavailable()
  const reader = response.body?.getReader()
  if (!reader) throw unavailable()
  const decoder = new TextDecoder()
  let size = 0
  let raw = ''
  // 限定行政區配合回應上限，避免把整縣大資料載進免費 Worker。
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      size += value.byteLength
      if (size > 256 * 1024) {
        await reader.cancel()
        throw unavailable()
      }
      raw += decoder.decode(value, { stream: true })
    }
  } catch {
    throw unavailable()
  }
  let payload
  try {
    payload = JSON.parse(raw + decoder.decode())
  } catch {
    throw unavailable()
  }
  if (payload?.success === false || payload?.success === 'false' || !payload?.records) throw unavailable()
  const data = { ...normalize(payload, county, district), fetched_at: new Date(Date.now()).toISOString() }
  ctx.waitUntil(caches.default.put(cacheKey, Response.json(data, {
    headers: { 'Cache-Control': 'public, max-age=1800' },
  })).catch(() => {}))
  return toForecast(location, target, dataset, data)
}
