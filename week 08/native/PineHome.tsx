import { useEffect, useRef, useState, type ReactNode } from 'react'
import './PineHome.css'

type Product = 'MNQ' | 'MES'
type Market = { key: string; symbol: Product; contract: string; count: number; first: number; last: number; close: number; svg: string }
type Archive = Market & { days: string[]; example: string }
type Signal = { time: number; side: number; lots: number; name: string }
type Inspection = { title: string; signals: Signal[] }
const et = new Intl.DateTimeFormat('ko-KR', { timeZone:'America/New_York', year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit',minute:'2-digit', hourCycle:'h23' })
const productName = { MNQ:'마이크로 나스닥 100', MES:'마이크로 S&P 500' }

async function read<T>(path:string, data?:object):Promise<T> {
  const response=await fetch('/api/risk-desk/strategy/'+path, data ? {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)
  } : {})
  if(!response.ok){
    const e=await response.json().catch(()=>({}))
    throw Error(typeof e.detail==='string'?e.detail:'자료를 불러오지 못했습니다 ('+response.status+').')
  }
  return response.json()
}

export function PineHome({children,replay}:{children:ReactNode;replay:boolean|null}){
  const [symbol,setSymbol]=useState<Product>('MNQ')
  const [market,setMarket]=useState<Market|null>(null)
  const [archive,setArchive]=useState<Archive|null>(null)
  const [day,setDay]=useState('')
  const [source,setSource]=useState('')
  const [inspect,setInspect]=useState<Inspection|null>(null)
  const [selected,setSelected]=useState('')
  const [busy,setBusy]=useState('')
  const [error,setError]=useState('')
  const watchFirst=new URLSearchParams(location.search).get('view')==='watchlist'
  const [showNH,setShowNH]=useState(watchFirst)
  const generation=useRef(0)
  function clearAnalysis(){
    generation.current++
    setInspect(null);setSelected('');setError('');setBusy('')
  }
  async function load(product:Product,date:string,connected=false){
    clearAnalysis()
    const token=generation.current
    setSymbol(product);setDay(date);setMarket(null);setBusy('시세 조회 중')
    try{
      const result=connected ? await read<Market>('quotes?symbol='+product,{}) :
        await read<Archive>('archive?'+new URLSearchParams(date?{symbol:product,day:date}:{symbol:product}))
      if(token!==generation.current)return
      setMarket(result)
      if('days' in result){const a=result as Archive;setArchive(a);setDay(a.key.slice(8))}
    }catch(e){if(token===generation.current)setError(String((e as Error).message))}
    finally{if(token===generation.current)setBusy('')}
  }
  useEffect(()=>{
    void load('MNQ','')
    return ()=>{generation.current++}
  },[])
  async function analyze(){
    if(!market||!source.trim())return
    clearAnalysis()
    const token=generation.current
    setBusy('신호 확인 중')
    try{
      const value=await read<Inspection>('inspect',{key:market.key,symbol,source})
      if(token===generation.current)setInspect(value)
    }catch(e){if(token===generation.current)setError((e as Error).message)}
    finally{if(token===generation.current)setBusy('')}
  }
  const side=(s:Signal)=>s.side===0?'청산':(s.side>0?'매수 ':'매도 ')+s.lots+'계약'
  async function openRisk(){
    const signal=inspect?.signals.find(s=>s.time===Number(selected)&&s.side)
    if(!signal||!market?.key.startsWith('archive/'))return
    const token=generation.current
    setBusy('신호 확인 중');setError('')
    try{
      const response=await fetch('/api/risk-desk/twin/signals/select',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({day:market.key.slice(8),symbol,source,timestamp_ms:signal.time,direction:signal.side,lots:signal.lots})})
      const result=await response.json()
      if(!response.ok)throw Error(typeof result.detail==='string'?result.detail:'이 신호를 분석으로 가져올 수 없습니다.')
      if(token===generation.current)window.location.assign('/?'+new URLSearchParams({view:'risk-desk',signal:result.key}).toString())
    }catch(e){if(token===generation.current)setError((e as Error).message)}
    finally{if(token===generation.current)setBusy('')}
  }
  const entries=inspect?.signals.filter(s=>s.side).slice().reverse()??[]
  const chosen=entries.find(s=>s.time===Number(selected))
  const minute=chosen&&market?(chosen.time-market.first)/60000:-1
  const reviewable=!!chosen&&minute>=20&&minute<=110&&chosen.lots>=1&&chosen.lots<=20
  const nativeWatch=<details className="pine-original" open={showNH} onToggle={e=>setShowNH(e.currentTarget.open)}>
    <summary>{replay?'NH 원본 홈 · 보관 시세':'NH 원본 홈 · 계좌와 관심종목'}</summary>{showNH&&children}
  </details>
  return <main className="pine-home" aria-label="전략 검증 홈">
    {watchFirst&&nativeWatch}
    <header><h1>TradingView 전략 검증</h1></header>
    <div className="pine-columns"><section aria-label="NH 시세" className="pine-market">
      <div className="pine-bar"><h2>{productName[symbol]}</h2>
        <select aria-label="검증 종목" value={symbol} onChange={e=>void load(e.target.value as Product,day)}><option>MNQ</option><option>MES</option></select></div>
      <div className="pine-bar pine-input"><label>보관 거래일 <select aria-label="보관 거래일" value={day} onChange={e=>void load(symbol,e.target.value)}>
        {(archive?.days??[]).slice().reverse().map(d=><option key={d}>{d}</option>)}</select></label>
        {replay===false && <button type="button" onClick={()=>void load(symbol,day,true)}>NH 수신 분봉 조회</button>}
        {(!market||market.key.startsWith('quote/')) && <button type="button" onClick={()=>void load(symbol,day)}>보관 분봉 열기</button>}</div>
      {market && <><p className="pine-quote"><strong>{market.close.toLocaleString('en-US',{minimumFractionDigits:2})}</strong> <span>{market.contract} · 마지막 봉 종가</span></p>
        <img className="pine-ohlc" alt={market.contract+' NH 1분봉'} src={'data:image/svg+xml;charset=utf-8,'+encodeURIComponent(market.svg)}/>
        <p className="pine-caption">{market.key.startsWith('archive/')?'NH 보관 분봉':'NH 조회 분봉'} · {et.format(market.first)} ~ {et.format(market.last)} 뉴욕 · {market.count}봉</p></>}
      <a href={'https://www.tradingview.com/chart/?symbol=CME_MINI%3A'+symbol+'Z2026&interval=1'} target="_blank" rel="noreferrer">TradingView 차트 ↗</a>
    </section><section className="pine-source">
      <div className="pine-bar"><h2><label htmlFor="homePine">Pine 전략</label></h2><button disabled={!archive||!!busy} onClick={()=>{clearAnalysis();setSource(archive!.example)}}>예제 불러오기</button></div>
      <textarea id="homePine" spellCheck={false} maxLength={20000} placeholder="TradingView Pine Editor에서 작성한 코드를 붙여넣으세요." value={source} disabled={!market||busy==='시세 조회 중'} onChange={e=>{clearAnalysis();setSource(e.target.value)}}/>
      <button className="pine-primary" disabled={!market||!source.trim()||!!busy} onClick={()=>void analyze()}>전략 신호 확인</button>
    </section></div>
    {busy&&<p role="status">{busy}</p>}{error&&<p className="pine-error" role="alert">{error}</p>}
    {inspect&&<section className="pine-inspection"><h2>{inspect.title}</h2>
      <p>선택한 분봉에서 진입 {entries.length}건 · 청산 {inspect.signals.length-entries.length}건</p>
      {inspect.signals.length>0&&<details><summary>신호 내역</summary><table><thead><tr><th>뉴욕 시각</th><th>전략 조건 이름</th><th>주문 내용</th></tr></thead>
        <tbody>{inspect.signals.slice().reverse().map(s=><tr key={s.time}><td>{et.format(s.time)}</td><td>{s.name}</td><td>{side(s)}</td></tr>)}</tbody></table></details>}
      {entries.length>0&&<form onSubmit={e=>{e.preventDefault();if(reviewable)void openRisk()}}>
        <h2>주문 전 계좌 위험</h2><label>비교할 진입 신호 <select required value={selected} onChange={e=>{generation.current++;setSelected(e.target.value);setError('');setBusy('')}}><option value="">신호 선택</option>
          {entries.map(s=><option key={s.time} value={s.time}>{et.format(s.time)} · {side(s)}</option>)}</select></label>
        {market?.key.startsWith('archive/')&&<><button type="button" className="pine-primary" disabled={!reviewable||!!busy} onClick={()=>void openRisk()}>선택한 신호로 계좌 위험 분석</button>
        {chosen&&!reviewable&&<p>시장 전망은 뉴욕 09:30~11:00 신호와 1~20계약을 지원합니다.</p>}</>}
        </form>}</section>}
    {!watchFirst&&nativeWatch}
  </main>
}
