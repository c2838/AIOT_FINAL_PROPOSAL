import {test} from 'node:test'
import assert from 'node:assert/strict'
import {answered, canAsk, inquiryId, mergeFeedback} from './src/services/feedback.ts'

const row=(id, version, status)=>({feedback_id:id, feedback_version:version, status})

test('inquiry is available only after a successful empty list',()=>{
  assert.equal(canAsk(undefined),false)
  assert.equal(canAsk({rows:[],error:'timeout'}),false)
  assert.equal(canAsk({rows:[]}),true)
  for(const status of ['pending','expired','confirmed','uncertain']){
    assert.equal(canAsk({rows:[row('a',1,status)]}),false)
  }
})

test('a timeout, stale GET or empty response cannot undo a successful PUT',()=>{
  const original=mergeFeedback(undefined,[row('a',1,'pending')])
  const saved=mergeFeedback(original,[row('a',2,'confirmed')])
  const failed={...saved,error:'timeout'}
  assert.equal(canAsk(failed),false)
  assert.deepEqual(mergeFeedback(failed,original.rows),saved)
  assert.deepEqual(mergeFeedback(saved,[]),saved)
  assert.equal(original.rows[0].feedback_version,1)
})

test('correction preserves legacy inquiries and separates late replies',()=>{
  const original={rows:[row('a',2,'confirmed'),row('b',2,'expired'),row('c',1,'pending')]}
  const {rows}=mergeFeedback(original,[row('a',3,'uncertain')])
  assert.deepEqual(rows.filter(answered),[row('a',3,'uncertain')])
  assert.deepEqual(rows.filter(r=>!answered(r)),original.rows.slice(1))
})

test('tabs agree on one id per event within A ID length',async()=>{
  const event='事'.repeat(100)
  const id=await inquiryId(event)
  assert.ok(id.length<=100)
  assert.equal(id,await inquiryId(event))
  assert.notEqual(id,await inquiryId('another-event'))
})
