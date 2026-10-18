'use client';

import { useEffect, useMemo, useRef, useState } from 'react';

import { MAX_UPLOAD_BYTES, scoringApi } from '../../lib/scoringApi';

interface UploadedEntry {
  name: string;
  size: number;
  sha256: string;
}

type Replacement = 'both' | 'factor' | 'score';

const STORAGE_KEY = 'scoring_upload_draft';

interface UploadDraft {
  factorSession: string | null;
  scoreSession: string | null;
  factors: UploadedEntry[];
  score: UploadedEntry | null;
  replacement: Replacement;
  replacementTouched: boolean;
}

function parseEntry(value: unknown): UploadedEntry | null {
  if (!value || typeof value !== 'object') return null;
  const entry = value as Record<string, unknown>;
  if (typeof entry.name !== 'string' || typeof entry.size !== 'number') return null;
  return {
    name: entry.name,
    size: entry.size,
    sha256: typeof entry.sha256 === 'string' ? entry.sha256 : '',
  };
}

function parseReplacement(value: unknown): Replacement {
  return value === 'factor' || value === 'score' || value === 'both' ? value : 'both';
}

/** 读取本标签页上一次未创建任务的暂存上传（服务端会话仍然有效）。 */
function readDraft(): UploadDraft | null {
  if (typeof window === 'undefined') return null;
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const draft = JSON.parse(raw) as Record<string, unknown>;
    const factorSession = typeof draft.factorSession === 'string' ? draft.factorSession : null;
    const scoreSession = typeof draft.scoreSession === 'string' ? draft.scoreSession : null;
    if (!factorSession && !scoreSession) return null;
    return {
      factorSession,
      scoreSession,
      factors: Array.isArray(draft.factors)
        ? draft.factors.map(parseEntry).filter((f): f is UploadedEntry => f !== null)
        : [],
      score: parseEntry(draft.score),
      replacement: parseReplacement(draft.replacement),
      replacementTouched: draft.replacementTouched === true,
    };
  } catch {
    return null;
  }
}

function saveDraft(draft: UploadDraft): void {
  if (typeof window === 'undefined') return;
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(draft));
  } catch {
    // 隐私模式/配额超限时忽略：持久化只是避免刷新丢状态。
  }
}

function clearDraft(): void {
  if (typeof window === 'undefined') return;
  try {
    window.sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // 同上。
  }
}

/**
 * 上传因子 `.so`（多选）与打分 `.pyz`。
 * 大文件先做客户端 200MB 预检，再流式上传并展示进度。
 */
export default function UploadPanel({
  onCreated,
  creating = false,
}: {
  onCreated: (factorSessionId?: string, scoreSessionId?: string) => void;
  creating?: boolean;
}) {
  const factorInput = useRef<HTMLInputElement>(null);
  const scoreInput = useRef<HTMLInputElement>(null);
  const [factorSession, setFactorSession] = useState<string | null>(null);
  const [scoreSession, setScoreSession] = useState<string | null>(null);
  const [factors, setFactors] = useState<UploadedEntry[]>([]);
  const [score, setScore] = useState<UploadedEntry | null>(null);
  const [progress, setProgress] = useState<Record<string, number>>({});
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [replacement, setReplacement] = useState<Replacement>('both');
  const [restored, setRestored] = useState(false);
  const replacementTouched = useRef(false);

  const total = useMemo(
    () => factors.reduce((sum, f) => sum + f.size, 0) + (score?.size ?? 0),
    [factors, score],
  );

  const needsFactor = replacement !== 'score';
  const needsScore = replacement !== 'factor';
  const canSubmit =
    !busy &&
    !creating &&
    (!needsFactor || (factorSession !== null && factors.length > 0)) &&
    (!needsScore || scoreSession !== null);
  const missing: string[] = [];
  if (needsFactor && factors.length === 0) missing.push('至少 1 个因子 .so');
  if (needsScore && scoreSession === null) missing.push('1 个 .pyz 打分构件');
  const submitHint = busy
    ? '正在上传…'
    : creating
      ? '正在创建升级任务…'
      : missing.length > 0
        ? `还需上传：${missing.join('、')}`
        : '将基于当前正式版本生成新的 release';

  useEffect(() => {
    const draft = readDraft();
    if (!draft) return;
    setFactorSession(draft.factorSession);
    setScoreSession(draft.scoreSession);
    setFactors(draft.factors);
    setScore(draft.score);
    setReplacement(draft.replacement);
    replacementTouched.current = draft.replacementTouched;
    setRestored(true);
  }, []);

  useEffect(() => {
    // 用户显式选过替换类型后不再自动改写。
    if (replacementTouched.current) return;
    if (factorSession && !scoreSession) setReplacement('factor');
    else if (!factorSession && scoreSession) setReplacement('score');
    else if (factorSession && scoreSession) setReplacement('both');
  }, [factorSession, scoreSession]);

  async function handleFactors(files: FileList | null) {
    if (!files?.length) return;
    setError(null);
    setBusy(true);
    let session = factorSession ?? undefined;
    let entries = factors;
    try {
      for (const file of Array.from(files)) {
        if (!file.name.endsWith('.so')) {
          setError(`${file.name} 不是 .so 文件`);
          continue;
        }
        if (file.size > MAX_UPLOAD_BYTES) {
          setError(`${file.name} 超过 200MB`);
          continue;
        }
        const result = await scoringApi.upload(
          file,
          'factor',
          (ratio) => setProgress((p) => ({ ...p, [file.name]: ratio })),
          session,
        );
        session = result.upload_session_id;
        setFactorSession(session);
        entries = [
          ...entries.filter((f) => f.name !== file.name),
          {
            name: file.name,
            size: file.size,
            sha256: result.files?.[0]?.sha256 ?? '',
          },
        ];
        setFactors(entries);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
      if (session) {
        saveDraft({
          factorSession: session,
          scoreSession,
          factors: entries,
          score,
          replacement,
          replacementTouched: replacementTouched.current,
        });
      }
    }
  }

  async function handleScore(files: FileList | null) {
    const file = files?.[0];
    if (!file) return;
    setError(null);
    if (!file.name.endsWith('.pyz')) {
      setError('打分构件必须是 .pyz');
      return;
    }
    setBusy(true);
    try {
      const result = await scoringApi.upload(
        file,
        'score',
        (ratio) => setProgress((p) => ({ ...p, [file.name]: ratio })),
        scoreSession ?? undefined,
      );
      const entry: UploadedEntry = {
        name: file.name,
        size: file.size,
        sha256: result.files?.[0]?.sha256 ?? '',
      };
      setScoreSession(result.upload_session_id);
      setScore(entry);
      saveDraft({
        factorSession,
        scoreSession: result.upload_session_id,
        factors,
        score: entry,
        replacement,
        replacementTouched: replacementTouched.current,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section style={{ border: '1px solid #ddd', borderRadius: 8, padding: 16 }}>
      <h3 style={{ marginTop: 0 }}>上传构件</h3>
      <p style={{ color: '#666', fontSize: 13 }}>
        单文件上限 200MB。因子 `.so` 只需上传本次要替换的文件；未上传的沿用
        当前正式版本，文件名相同则覆盖。打分是一个 `.pyz`。
      </p>

      <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap' }}>
        <div>
          <strong>因子 .so（可多选，仅本次替换）</strong>
          <div style={{ marginTop: 8 }}>
            <input
              ref={factorInput}
              type="file"
              accept=".so"
              multiple
              disabled={busy}
              onChange={(e) => void handleFactors(e.target.files)}
            />
          </div>
          <ul style={{ fontSize: 13, paddingLeft: 18 }}>
            {factors.map((f) => (
              <li key={f.name}>
                {f.name} · {(f.size / 1024 / 1024).toFixed(1)}MB
                {progress[f.name] != null && progress[f.name] < 1
                  ? ` · ${Math.round(progress[f.name] * 100)}%`
                  : ' · 已上传'}
                <div style={{ color: '#999', fontSize: 11 }}>{f.sha256}</div>
              </li>
            ))}
            {factors.length > 0 && (
              <li style={{ color: '#666' }}>本次上传 {factors.length} 个因子</li>
            )}
          </ul>
        </div>

        <div>
          <strong>打分 .pyz</strong>
          <div style={{ marginTop: 8 }}>
            <input
              ref={scoreInput}
              type="file"
              accept=".pyz"
              disabled={busy}
              onChange={(e) => void handleScore(e.target.files)}
            />
          </div>
          {score && (
            <div style={{ fontSize: 13 }}>
              {score.name} · {(score.size / 1024 / 1024).toFixed(1)}MB · 已上传
              <div style={{ color: '#999', fontSize: 11 }}>{score.sha256}</div>
            </div>
          )}
        </div>
      </div>

      <div style={{ marginTop: 12 }}>
        <strong style={{ fontSize: 13 }}>替换类型</strong>
        <div style={{ display: 'flex', gap: 16, marginTop: 6, fontSize: 13 }}>
          {(
            [
              ['both', '同时替换因子 + 打分'],
              ['factor', '只换因子'],
              ['score', '只换 Python 打分'],
            ] as Array<[Replacement, string]>
          ).map(([value, label]) => (
            <label key={value}>
              <input
                type="radio"
                name="replacement"
                value={value}
                checked={replacement === value}
                onChange={() => {
                  replacementTouched.current = true;
                  setReplacement(value);
                  saveDraft({
                    factorSession,
                    scoreSession,
                    factors,
                    score,
                    replacement: value,
                    replacementTouched: true,
                  });
                }}
              />{' '}
              {label}
            </label>
          ))}
        </div>
        <p style={{ fontSize: 12, color: '#666', marginBottom: 0 }}>
          静态校验在任务创建后的 `validate_factor` / `validate_score` 步骤执行，
          结果会显示在下方步骤时间线；这里只做文件名、大小与哈希预检。
        </p>
      </div>

      {restored && (
        <p style={{ fontSize: 12, color: '#0c4a6e', margin: '8px 0 0' }}>
          已恢复上次未创建任务的暂存上传。{' '}
          <button
            type="button"
            onClick={() => {
              clearDraft();
              setFactorSession(null);
              setScoreSession(null);
              setFactors([]);
              setScore(null);
              setProgress({});
              setError(null);
              setReplacement('both');
              replacementTouched.current = false;
              setRestored(false);
            }}
            style={{
              border: 'none',
              background: 'none',
              padding: 0,
              color: '#2563eb',
              cursor: 'pointer',
              fontSize: 12,
              textDecoration: 'underline',
            }}
          >
            清空
          </button>
        </p>
      )}

      {error && <p style={{ color: '#b91c1c' }}>{error}</p>}
      <p style={{ fontSize: 12, color: '#666' }}>合计 {(total / 1024 / 1024).toFixed(1)}MB</p>
      <p
        style={{
          color: canSubmit ? '#166534' : '#b45309',
          fontSize: 13,
          margin: '12px 0 8px',
        }}
      >
        {submitHint}
      </p>

      <button
        type="button"
        disabled={!canSubmit}
        onClick={() => {
          if (!canSubmit) return;
          clearDraft();
          setRestored(false);
          onCreated(
            needsFactor ? factorSession ?? undefined : undefined,
            needsScore ? scoreSession ?? undefined : undefined,
          );
        }}
        style={{
          padding: '10px 20px',
          fontSize: 15,
          fontWeight: 600,
          color: '#fff',
          background: canSubmit ? '#2563eb' : '#9ca3af',
          border: 'none',
          borderRadius: 6,
          cursor: canSubmit ? 'pointer' : 'not-allowed',
        }}
      >
        {creating ? '正在创建升级任务…' : '开始替换（创建升级任务）'}
      </button>
    </section>
  );
}
