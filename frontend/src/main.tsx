import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

type Health = {
  live: string; postgres: string; redis: string; mode: string; message: string;
};
const pending: Health = { live: '检查中', postgres: '检查中', redis: '检查中', mode: '待获取', message: '正在请求后端' };

async function check(signal: AbortSignal): Promise<Health> {
  const state = { ...pending };
  try {
    const response = await fetch('/api/health/live', { signal, cache: 'no-store' });
    const body = await response.json();
    if (!response.ok || body.status !== 'alive' || !['REAL', 'FIXTURE'].includes(body.data_mode)) throw new Error();
    state.live = '可连接';
    state.mode = body.data_mode;
  } catch {
    state.live = '不可连接';
    state.mode = '未知';
  }
  try {
    const response = await fetch('/api/health/ready', { signal, cache: 'no-store' });
    const body = await response.json();
    if (response.ok && body.status === 'ready' && body.dependencies?.postgresql === 'ok' && body.dependencies?.redis === 'ok') {
      state.postgres = state.redis = '就绪';
      state.message = 'PostgreSQL 与 Redis 真实探测通过';
    } else if (response.status === 503 && body.error?.code === 'DEPENDENCY_UNAVAILABLE' && Array.isArray(body.error.details)) {
      for (const [dependency, key] of [['postgresql', 'postgres'], ['redis', 'redis']] as const) {
        const detail = body.error.details.find((entry: { path: string; reason: string }) => entry.path === dependency);
        state[key] = detail?.reason === 'ok' ? '就绪' : detail?.reason === 'unavailable' ? '不可用' : '状态未知';
      }
      state.message = '依赖未就绪（HTTP 503），可恢复服务后重试';
    } else throw new Error();
  } catch {
    state.postgres = state.redis = '状态未知';
    state.message = '无法取得就绪状态，请检查 API 及代理连接';
  }
  return state;
}

function App() {
  const [health, setHealth] = useState<Health>(pending);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 8000);
    setLoading(true);
    setHealth(pending);
    void check(controller.signal).then(result => {
      if (!cancelled) { setHealth(result); setLoading(false); }
    });
    let cancelled = false;
    return () => { cancelled = true; controller.abort(); window.clearTimeout(timeout); };
  }, [refresh]);
  return <main>
    <p className="eyebrow">TRAVEL MAKER / P0-01</p>
    <h1>运行环境连接状态</h1>
    <p>当前仅交付工程与隔离环境。账户、行程和 Agent 功能尚未实现。</p>
    <section aria-live="polite" aria-busy={loading}>
      <dl>{[['API 存活', health.live], ['PostgreSQL', health.postgres], ['Redis', health.redis], ['数据模式', health.mode]].map(([label, value]) =>
        <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
      <p role="status">{health.message}</p>
      {health.mode === 'FIXTURE' && <p className="notice">FIXTURE 开发样例模式；不代表真实旅游事实。</p>}
      <button disabled={loading} onClick={() => setRefresh(value => value + 1)}>{loading ? '检查中…' : '重新检查'}</button>
    </section>
    <p className="footnote">结果是最近一次请求的快照。点击重新检查可获取最新状态。REAL 在此仅表示直接探测项目基础设施。</p>
  </main>;
}

createRoot(document.getElementById('root')!).render(<App />);
