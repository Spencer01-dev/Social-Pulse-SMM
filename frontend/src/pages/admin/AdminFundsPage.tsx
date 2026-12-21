import React, { useCallback, useEffect, useState } from 'react';
import apiClient from '../../services/api';
import { paymentsService } from '../../services/payments';

type Account = { id: string; username: string; email: string; balance: number; panel: string | null };

const input = 'px-3 py-2 bg-slate-950/60 border border-slate-800 rounded-xl text-white text-sm';

export const AdminFundsPage: React.FC = () => {
  const [data, setData] = useState<{ scope?: string; owners: Account[]; customers: Account[] }>({ owners: [], customers: [] });
  const [search, setSearch] = useState('');
  const [amounts, setAmounts] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');

  const load = useCallback(async () => {
    try {
      const res = await apiClient.get('/admin/wallet/accounts', { params: { search } });
      setData(res.data);
    } catch {
      setMessage('Could not load accounts.');
    }
  }, [search]);
  useEffect(() => { load(); }, [load]);

  const adjust = async (key: string, a: Account, sign: number) => {
    const amount = Math.abs(Number(amounts[key]));
    if (!amount || !window.confirm(`${sign > 0 ? 'Add' : 'Remove'} KES ${amount} ${sign > 0 ? 'to' : 'from'} ${a.username}?`)) return;
    setBusy(true);
    try {
      await paymentsService.adjustUserBalance({ user_id: a.id, amount: sign * amount, reason: 'Funds panel adjustment' });
      setAmounts((v) => ({ ...v, [key]: '' }));
      setMessage(`Updated ${a.username}.`);
      await load();
    } catch (err: any) {
      setMessage(err.response?.data?.detail || err.message);
    } finally {
      setBusy(false);
    }
  };

  const list = (title: string, rows: Account[]) => (
    <section className="glass-card rounded-2xl p-4 border border-slate-800">
      <h2 className="text-lg font-bold text-white mb-2">{title}</h2>
      {rows.length === 0 && <p className="text-sm text-slate-400">No accounts found.</p>}
      {rows.map((a) => {
        const key = `${title}-${a.id}-${a.panel}`;
        return (
          <div key={key} className="flex flex-wrap items-center justify-between gap-2 py-3 border-b border-slate-800/60">
            <div>
              <span className="font-bold text-white block">{a.username}{a.panel ? `, ${a.panel}` : ''}</span>
              <span className="text-xs text-slate-400 block">{a.email}</span>
              <span className="font-mono text-emerald-400">KES {a.balance.toFixed(2)}</span>
            </div>
            <div className="flex gap-2">
              <input className={`${input} w-28`} type="number" min="0" placeholder="Amount" value={amounts[key] || ''} onChange={(e) => setAmounts({ ...amounts, [key]: e.target.value })} />
              <button className={`${input} bg-emerald-600`} disabled={busy} onClick={() => adjust(key, a, 1)}>Add</button>
              <button className={input} disabled={busy} onClick={() => adjust(key, a, -1)}>Remove</button>
            </div>
          </div>
        );
      })}
    </section>
  );

  return (
    <div className="space-y-4">
      <h1 className="text-2xl font-bold text-white">Funds</h1>
      {message && <p role="status" className="text-sm text-slate-300">{message}</p>}
      {data.scope !== 'panel' && list('Child panel owners', data.owners)}
      <input className={`${input} w-full`} placeholder="Search customers by email, username or phone" value={search} onChange={(e) => setSearch(e.target.value)} />
      {list('Customers', data.customers)}
    </div>
  );
};
