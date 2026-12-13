import type {Feedback} from '../types'

export type Ledger = {rows?:Feedback[]; error?:string}
export const answered = (r:Feedback) => ['confirmed','uncertain'].includes(r.status)
export const canAsk = (entry?:Ledger) => entry?.rows?.length===0 && !entry.error

// Requests can finish out of order. A's history is append-only, even after expiration.
export function mergeFeedback(previous:Ledger|undefined, incoming:Feedback[]):Ledger {
  const rows=new Map(previous?.rows?.map(row=>[row.feedback_id,row]))
  for(const r of incoming){
    if(r.feedback_version>(rows.get(r.feedback_id)?.feedback_version??0))rows.set(r.feedback_id,r)
  }
  return {rows:[...rows.values()]}
}

export async function inquiryId(eventId:string){
  const bytes=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(eventId))
  return 'web-'+Array.from(new Uint8Array(bytes),n=>n.toString(16).padStart(2,'0')).join('')
}
