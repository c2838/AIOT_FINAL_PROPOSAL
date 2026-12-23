import project from './generated/project.mjs'

const first = Date.parse(project.first)
const last = Date.parse(project.last)
const warmup = 55 * 60_000
const end = last + 30_000 // 最後一筆仍保留一個採樣間隔，下一輪再切換。
const loop = end - first - warmup

export function playback(now, epoch) {
  // 每輪一開始就顯示原始資料的前 55 分鐘。暖身視窗保留第一筆。
  const elapsed = now - epoch
  return {
    cycle: 1 + Math.floor(elapsed / loop),
    source: first + warmup + elapsed % loop,
    floor: first,
  }
}

function projected(row, clock, now) {
  const offset = now - clock.source
  const measured = row.measured_ms + offset
  return {
    schema_version: 1,
    room_id: project.room,
    device_id: 'replay-sensor-01',
    measurement_id: `replay:${clock.cycle}:${row.measured_ms}`,
    measured_at: new Date(measured).toISOString(),
    received_at: new Date(row.received_ms + offset).toISOString(),
    temperature_c: row.temperature_c,
    relative_humidity_pct: row.relative_humidity_pct,
    quality_flag: row.quality_flag,
    is_stale: now - measured > 15 * 60_000,
  }
}

export async function readLatest(db, clock, now) {
  const row = await db.prepare(
    'SELECT * FROM demo_readings WHERE measured_ms BETWEEN ? AND ? ORDER BY measured_ms DESC LIMIT 1'
  ).bind(clock.floor, clock.source).first()
  return row ? projected(row, clock, now) : null
}

export async function readWindow(db, clock, now, from, to) {
  const offset = now - clock.source
  // 只有目前這一輪。量測缺口照原始時間呈現，首尾不混在同一折線。
  const result = await db.prepare(
    'SELECT * FROM demo_readings WHERE measured_ms BETWEEN ? AND ? ORDER BY measured_ms'
  ).bind(Math.max(clock.floor, from - offset), Math.min(clock.source, to - 1 - offset)).all()
  return result.results.map(row => projected(row, clock, now))
}
