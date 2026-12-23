import {useEffect, useRef, useState} from 'react'
import Icon from './Icon'
import {answered, canAsk, inquiryId, mergeFeedback, type Ledger} from '../services/feedback'
import {api, ApiError, query, reason} from '../services/api'
import {Candidate, Feedback, fromTaipei, toInput, label, stamp} from '../types'

const endpoint = (id:string) => '/feedback/' + encodeURIComponent(id)
const list = (id:string) => api<Feedback[]>('/feedback?' + query({event_id:id}))
const summary = (r:Feedback) => [label(r.status), r.operation_label && label(r.operation_label),
  r.operation_at && '操作 ' + stamp(r.operation_at)].filter(Boolean).join(' · ')

function EventInfo({item:e}:{item:Candidate}){
  return <>
    <code>{e.event_id}</code>
    <h3>室內溫濕度變化</h3>
    <p className="muted">{stamp(e.start_at)} 至 {e.end_at?stamp(e.end_at):'尚未結束'}<br/>
      偵測 {stamp(e.detected_at)} · 事件第 {e.event_version} 版 · {label(e.quality_flag)}</p>
    <div className="event-values">
      <span>溫度變化 <b>{String(e.features.temperature_delta_c??'—')} °C</b></span>
      <span>濕度變化 <b>{String(e.features.relative_humidity_delta_pct_points??'—')} 百分點</b></span>
    </div>
  </>
}

type Save = (rows:Feedback[])=>void
function Inquiry({item,update}:{item:Candidate;update:Save}){
  const [busy,setBusy]=useState(false), [error,setError]=useState('')
  const lock=useRef(false), attempt=useRef<object|null>(null)
  async function ask(){
    if(lock.current)return
    lock.current=true
    setBusy(true)
    setError('')
    try{
      const rows=await list(item.event_id)
      if(rows.length){update(rows);return}
      // Concurrent tabs use one ID per event. A rejects a second body with a different timestamp.
      if(!attempt.current){
        const id=await inquiryId(item.event_id)
        const t=Date.now()
        attempt.current={feedback_id:id,event_id:item.event_id,asked_at:new Date(t).toISOString(),
          expires_at:new Date(t+15*60000).toISOString()}
      }
      const saved=await api<Feedback>('/feedback','POST',attempt.current)
      update([saved])
    }catch(e){
      setError(e instanceof ApiError && e.status===409?'已有其他視窗開始詢問，請重新查詢。':reason(e))
    }finally{lock.current=false;setBusy(false)}
  }
  return <>
    <button className="primary" disabled={busy} onClick={ask}>開始詢問</button>
    {error&&<p className="notice" role="alert">{error}</p>}
  </>
}

function ResponseEditor({row,update}:{row:Feedback;update:Save}){
  const [editing,setEditing]=useState(!answered(row))
  const [baseVersion,setBaseVersion]=useState(row.feedback_version)
  const [choice,setChoice]=useState(''), [time,setTime]=useState('')
  const [busy,setBusy]=useState(false), [error,setError]=useState('')
  const [versions,setVersions]=useState<Feedback[]>([])
  const lock=useRef(false), retry=useRef<{key:string;at:string}|null>(null)
  const path=endpoint(row.feedback_id)
  function edit(){
    setBaseVersion(row.feedback_version)
    setChoice(row.status==='uncertain'?'uncertain':row.operation_label||'')
    setTime(toInput(row.operation_at))
    setEditing(true)
  }
  async function task(action:()=>Promise<void>){
    if(lock.current)return
    lock.current=true
    setBusy(true)
    setError('')
    try{await action()}catch(e){setError(reason(e))}
    finally{setBusy(false);lock.current=false}
  }
  async function history(){
    const rows=await api<Feedback[]>(path+'/history')
    const latest=rows.at(-1)
    if(!latest||latest.feedback_version<row.feedback_version)throw new Error('版本紀錄尚未同步，請重試。')
    setVersions(rows)
    update([latest])
  }
  async function save(){
    if(!choice)return
    const key=JSON.stringify([row.feedback_version,choice,time])
    if(retry.current?.key!==key)retry.current={key,at:new Date().toISOString()}
    const saved=await api<Feedback>(path,'PUT',{feedback_version:row.feedback_version,
      status:choice==='uncertain'?'uncertain':'confirmed',replied_at:retry.current.at,
      operation_label:choice==='uncertain'?null:choice,
      operation_at:['none','uncertain'].includes(choice)?null:fromTaipei(time)})
    // Commit the PUT result before any further GET. A failed refresh cannot undo a successful write.
    update([saved])
    setVersions(prev=>prev.length && prev.at(-1)!.feedback_version+1===saved.feedback_version?[...prev,saved]:prev)
    setEditing(false)
    retry.current=null
  }
  return <div className="feedback-row">
    <p><b>{summary(row)}</b> · 第 {row.feedback_version} 版</p>
    <small>詢問 {stamp(row.asked_at)} · {row.replied_at?'回覆 '+stamp(row.replied_at):'期限 '+stamp(row.expires_at)}</small>
    {editing?<fieldset disabled={busy}>
      <legend>{answered(row)?'更正此回覆':'當時有操作設備嗎？'}</legend>
      {baseVersion!==row.feedback_version&&<p className="notice">已取得新版本，保留你的草稿。請比對上方回覆再送出。</p>}
      <div className="choices">{['ac','dehumidifier','window','mixed','none','other','uncertain'].map(k=>
        <button type="button" key={k} aria-pressed={choice===k} className={choice===k?'chosen':''}
          onClick={()=>setChoice(k)}>{label(k)}</button>)}</div>
      <label>實際操作時間（可略）<input type="datetime-local" step="0.001" disabled={['uncertain','none'].includes(choice)}
        value={time} onChange={e=>setTime(e.target.value)}/></label>
      <button className="primary wide" disabled={!choice} onClick={()=>task(save)}>
        {answered(row)?'儲存更正':row.status==='expired'?'補交回覆':'送出回覆'}</button>
      {answered(row)&&<button onClick={()=>setEditing(false)}>取消更正</button>}
    </fieldset>:<button disabled={busy} onClick={edit}>更正回覆</button>}
    <details onToggle={e=>{if(e.currentTarget.open)void task(history)}}>
      <summary>查閱版本紀錄</summary>
      {versions.map(v=><p key={v.feedback_version}>第 {v.feedback_version} 版 · {summary(v)}<br/>
        <small>{stamp(v.updated_at)}</small></p>)}
      {versions.at(-1)?.feedback_version!==row.feedback_version&&<small>尚未取得完整紀錄</small>}
      <button disabled={busy} onClick={()=>task(history)}>重新讀取版本</button>
    </details>
    {error&&<p role="alert" className="notice">{error}</p>}
  </div>
}

export function Events({items,error,featuredEventId}:{items:Candidate[];error:string;featuredEventId?:string}){
  const [ledger,setLedger]=useState<Record<string,Ledger>>({})
  // An older GET may finish after a successful save. Never replace a newer version or forget a known ID.
  function merge(id:string,incoming:Feedback[]){
    setLedger(prev=>({...prev,[id]:mergeFeedback(prev[id],incoming)}))
  }
  async function load(id:string){
    try{merge(id,await list(id))}
    catch(e){setLedger(prev=>({...prev,[id]:{...prev[id],error:reason(e)}}))}
  }
  useEffect(()=>{for(const e of items)void load(e.event_id)},[items])
  const pending:React.ReactElement[]=[],history:React.ReactElement[]=[]
  for(const item of items){
    const id=item.event_id
    const entry=ledger[id]
    const update=(rows:Feedback[])=>merge(id,rows)
    const rows=entry?.rows
    const cards=rows?.length?rows:[undefined]
    for(const row of cards){
      const section=row&&answered(row)?history:pending
      section.push(<article key={JSON.stringify([id,row?.feedback_id])} className="event-card">
        {id===featuredEventId&&<p className="muted">歷史實測事件範例 · 此處回覆用於展示</p>}
        <EventInfo item={item}/>
        {!rows&&!entry?.error&&<p>查詢中…</p>}
        {entry?.error&&<p className="notice" role="alert">{entry.error}</p>}
        {canAsk(entry)&&<Inquiry item={item} update={update}/>}
        {row&&<ResponseEditor row={row} update={update}/>}
        <div className="actions"><button onClick={()=>load(id)}>重新查詢</button></div>
      </article>)
    }
  }
  // Keep the same keyed editor across sections if another tab answers during an edit.
  const sections=[
    <h3 key="pending">待回饋</h3>,
    ...pending,
    !pending.length&&<p key="empty" className="muted">{error?'資料讀取失敗':'目前沒有待回饋事件。'}</p>,
    <h3 key="history">歷史回覆</h3>,
    ...history,
    !history.length&&<p key="empty-history" className="muted">本次事件清單內尚無回覆。</p>
  ]
  return <section className="panel" id="events">
    <div className="section-title"><span className="tile amber"><Icon name="event"/></span>
      <div><small className="panel-label">事件監測</small><h2>事件詢問與回饋</h2></div>
      <span className="event-count">{items.length}</span></div>
    <p className="muted">同一事件只需詢問一次。逾時可補交，已回覆可更正。</p>
    {error&&<p className="notice">{error}</p>}
    {sections}
  </section>
}
