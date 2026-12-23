export class Problem extends Error {
  constructor(status, code, message) {
    super(message)
    this.status = status
    this.code = code
  }
}

export function json(body, status = 200, headers = {}) {
  // 即時回放與瀏覽器專屬回覆不得被共用 CDN 快取。
  return Response.json(body, { status, headers: { 'Cache-Control': 'no-store', ...headers } })
}

export async function readJson(request, maxBytes = 8192) {
  const reader = request.body?.getReader()
  if (!reader) throw new Problem(422, 'invalid', '請提供 JSON 資料。')
  const decoder = new TextDecoder()
  let size = 0
  let text = ''
  // 讀到上限就停止，避免公開端點為過大的輸入分配記憶體。
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    size += value.byteLength
    if (size > maxBytes) {
      await reader.cancel()
      throw new Problem(413, 'invalid', '輸入資料太長。')
    }
    text += decoder.decode(value, { stream: true })
  }
  try {
    const data = JSON.parse(text + decoder.decode())
    if (data && typeof data === 'object' && !Array.isArray(data)) return data
  } catch {
    // 回傳相同錯誤，不將原始輸入寫進日誌。
  }
  throw new Problem(422, 'invalid', '請提供 JSON 物件。')
}

export function timestamp(value) {
  if (typeof value !== 'string' || !/T.+(?:Z|[+-]\d{2}:\d{2})$/.test(value)) {
    throw new Problem(422, 'invalid', '時間須包含時區。')
  }
  const result = Date.parse(value)
  if (!Number.isFinite(result)) throw new Problem(422, 'invalid', '時間格式無效。')
  return result
}
