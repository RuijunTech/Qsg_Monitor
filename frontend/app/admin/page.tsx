import Link from 'next/link';

export const metadata = { title: '管理控制台' };

export default function AdminHomePage() {
  return (
    <main style={{ maxWidth: 720, margin: '0 auto', padding: 24 }}>
      <h1>管理控制台</h1>
      <ul style={{ lineHeight: 2 }}>
        <li>
          <Link href="/admin/scoring">打分版本切换</Link>
          <span style={{ color: '#666', fontSize: 13 }}> · 上传构件、候选验证、确认切换与回滚</span>
        </li>
      </ul>
    </main>
  );
}
