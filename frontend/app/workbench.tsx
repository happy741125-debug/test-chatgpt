"use client";

import { FormEvent, useEffect, useRef, useState } from "react";

const statuses = ["PENDING", "OPEN", "IN_PROGRESS", "BLOCKED", "DONE", "DISMISSED"] as const;
type WorkStatus = typeof statuses[number];
type Filter = WorkStatus | "ALL";
type Action = "approve" | "dismiss" | "start" | "block" | "complete" | "reopen" | "edit";

type HistoryEntry = {
  action: string;
  from_status: WorkStatus | null;
  to_status: WorkStatus;
  actor: string;
  note: string | null;
  occurred_at: string;
  version: number;
  owner_name?: string | null;
  due_date?: string | null;
};

type WorkItem = {
  id: string;
  title: string;
  context: string | null;
  source_type: "LINE" | "PLAUD" | "GMAIL" | "CALENDAR";
  source_label: string;
  source_url: string | null;
  occurred_at: string | null;
  status: WorkStatus;
  suggested_owner: string | null;
  suggested_due_date: string | null;
  owner_name: string | null;
  due_date: string | null;
  note: string | null;
  created_at: string;
  updated_at: string;
  version: number;
  history?: HistoryEntry[];
  history_has_more?: boolean;
};

type WorkPage = { items: WorkItem[]; has_more: boolean; counts?: Partial<Record<WorkStatus, number>> };
type Changes = { owner_name?: string; due_date?: string | null; note?: string | null };
const pageSize = 30;

const statusLabels: Record<WorkStatus, string> = {
  PENDING: "待決定", OPEN: "待開始", IN_PROGRESS: "進行中", BLOCKED: "受阻", DONE: "已完成", DISMISSED: "不交辦",
};
const actionLabels: Record<Action, string> = {
  approve: "確認建立任務",
  dismiss: "確認不交辦",
  start: "開始處理",
  block: "標記受阻",
  complete: "確認結案",
  reopen: "重新開啟",
  edit: "儲存變更",
};
const sourceLabels: Record<WorkItem["source_type"], string> = {
  LINE: "貨達群聊", PLAUD: "PLAUD 錄音", GMAIL: "Gmail", CALENDAR: "Google 行事曆",
};
const statusPriority: Record<WorkStatus, number> = {
  PENDING: 0, BLOCKED: 1, OPEN: 2, IN_PROGRESS: 2, DONE: 3, DISMISSED: 4,
};
const emptyLabels: Record<Filter, string> = {
  ALL: "目前沒有待決定事項或已建立的工作。",
  PENDING: "目前沒有待決定事項。",
  OPEN: "目前沒有待開始的工作。",
  IN_PROGRESS: "目前沒有進行中的工作。",
  BLOCKED: "目前沒有受阻的工作。",
  DONE: "目前沒有已完成的工作。",
  DISMISSED: "目前沒有判定不交辦的事項。",
};

class RequestError extends Error {
  constructor(readonly status: number, message: string) {
    super(message);
  }
}

function fail(response: Response, fallback: string): never {
  const { status } = response;
  if (status === 401 || status === 403) throw new RequestError(status, "管理權限驗證失敗，請登出後再登入。");
  if (status === 409) throw new RequestError(status, "這筆工作已被更新。請重新載入，確認最新內容後再操作。");
  if (status === 422) throw new RequestError(status, "請確認負責人、日期或說明符合欄位要求。");
  throw new RequestError(status, fallback);
}

function inTaipei(iso: string) {
  const parsed = new Date(iso);
  return Number.isNaN(parsed.getTime()) ? "時間未確認" : new Intl.DateTimeFormat("zh-TW", {
    timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).format(parsed);
}

function taipeiDay() {
  const parts = new Intl.DateTimeFormat("en", {
    timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts();
  return ["year", "month", "day"].map((part) => parts.find((item) => item.type === part)?.value).join("-");
}

function active(item: WorkItem) {
  return item.status === "OPEN" || item.status === "IN_PROGRESS" || item.status === "BLOCKED";
}

function overdue(item: WorkItem, today: string) {
  return active(item) && item.due_date !== null && item.due_date < today;
}

function sortItems(items: WorkItem[], today: string) {
  return [...items].sort((a, b) => {
    const rank = (item: WorkItem) => item.status === "PENDING" ? 0 : overdue(item, today) ? 1 : statusPriority[item.status] + 1;
    return rank(a) - rank(b)
      || (active(a) && active(b) ? (a.due_date ?? "9999").localeCompare(b.due_date ?? "9999") : 0)
      || b.updated_at.localeCompare(a.updated_at)
      || a.id.localeCompare(b.id);
  });
}

// Render only HTTPS links going to approved first-party source hosts.
function sourceLink(url: string | null) {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" && !parsed.username && !parsed.password
      && ["drive.google.com", "docs.google.com", "mail.google.com", "calendar.google.com", "web.plaud.ai"].includes(parsed.hostname)
      ? parsed.href : null;
  } catch {
    return null;
  }
}

function WorkCard({ item, today, featured, onMutate, onRefresh, onDetails }: {
  item: WorkItem;
  today: string;
  featured?: boolean;
  onMutate: (item: WorkItem, action: Action, changes: Changes) => Promise<void>;
  onRefresh: () => void;
  onDetails: (id: string) => Promise<WorkItem>;
}) {
  const [owner, setOwner] = useState(item.owner_name ?? "");
  const [date, setDate] = useState(item.due_date ?? "");
  const [note, setNote] = useState("");
  const [mode, setMode] = useState<Action | null>(item.status === "PENDING" ? "approve" : null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ message: string; stale: boolean } | null>(null);
  const [history, setHistory] = useState(item.history ?? []);
  const [older, setOlder] = useState(Boolean(item.history_has_more));
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState("");
  const cardRef = useRef<HTMLElement | null>(null);
  const pending = item.status === "PENDING";
  const link = sourceLink(item.source_url);
  const showOwner = mode === "approve" || mode === "edit";
  const mandatoryNote = mode === "complete" || mode === "block";

  useEffect(() => {
    if (!featured || !cardRef.current) return;
    cardRef.current.focus({ preventScroll: true });
    cardRef.current.scrollIntoView({ block: "nearest" });
  }, [featured]);

  async function loadHistory() {
    if (historyLoading || history.length) return;
    setHistoryLoading(true);
    setHistoryError("");
    try {
      const details = await onDetails(item.id);
      setHistory(details.history ?? []);
      setOlder(Boolean(details.history_has_more));
    } catch (caught) {
      setHistoryError(caught instanceof Error ? caught.message : "異動紀錄暫時無法載入。");
    } finally {
      setHistoryLoading(false);
    }
  }

  function setAction(next: Action | null) {
    setMode(next);
    setNote("");
    setError(null);
  }

  async function mutate(action: Action, changes: Changes = {}) {
    setBusy(true);
    setError(null);
    try {
      await onMutate(item, action, changes);
    } catch (caught) {
      setError({
        message: caught instanceof Error ? caught.message : "工作未更新，請稍後再試。",
        stale: caught instanceof RequestError && caught.status === 409,
      });
    } finally {
      setBusy(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!mode || busy) return;
    if (showOwner && !owner.trim()) {
      setError({ message: "請先填入你確認的負責人。建議角色不會自動指派。", stale: false });
      return;
    }
    if (mandatoryNote && !note.trim()) {
      setError({ message: mode === "complete" ? "請填寫處理結果後再結案。" : "請填寫受阻原因。", stale: false });
      return;
    }
    const changes: Changes = showOwner ? { owner_name: owner.trim(), due_date: date || null } : {};
    if (note.trim()) changes.note = note.trim();
    void mutate(mode, changes);
  }

  return (
    <article className={`wb-card${featured ? " wb-featured" : ""}`} ref={cardRef} tabIndex={featured ? -1 : undefined} aria-labelledby={`wb-title-${item.id}`}>
      <header className="wb-card-head">
        <div>
          <div className="wb-badges">
            {featured && <span className="wb-tag">從 LINE 開啟</span>}
            <span className={`wb-tag wb-tag-${item.status.toLowerCase()}`}>{statusLabels[item.status]}</span>
            {overdue(item, today) && <span className="wb-tag wb-tag-overdue">已逾期</span>}
          </div>
          <h3 id={`wb-title-${item.id}`}>{item.title}</h3>
        </div>
      </header>
      {item.context && <p className="wb-context">{item.context}</p>}
      <div className="wb-source">
        <span>{sourceLabels[item.source_type]}{item.source_label ? ` · ${item.source_label}` : ""}</span>
        {item.occurred_at && <time dateTime={item.occurred_at}>{inTaipei(item.occurred_at)} 台北</time>}
        {link && <a href={link} target="_blank" rel="noopener noreferrer">查看原始來源<span className="wb-sr">（另開視窗）</span></a>}
      </div>
      {pending ? (
        <dl className="wb-meta">
          <div><dt>建議負責角色</dt><dd>{item.suggested_owner || "待確認"}</dd></div>
          <div><dt>建議期限</dt><dd>{item.suggested_due_date || "待確認"}</dd></div>
        </dl>
      ) : item.status !== "DISMISSED" && (
        <dl className="wb-meta">
          <div><dt>負責人</dt><dd>{item.owner_name || "未指定"}</dd></div>
          <div><dt>期限</dt><dd>{item.due_date || "未指定"}</dd></div>
        </dl>
      )}
      {item.note && <p className="wb-note"><strong>{item.status === "DONE" ? "處理結果" : item.status === "BLOCKED" ? "受阻原因" : "最新備註"}</strong> {item.note}</p>}

      {!mode && (
        <div className="wb-actions">
          {(item.status === "OPEN" || item.status === "BLOCKED") && (
            <button type="button" className="wb-primary" disabled={busy} onClick={() => void mutate("start")}>{item.status === "BLOCKED" ? "恢復處理" : "開始處理"}</button>
          )}
          {active(item) && <>
            <button type="button" disabled={busy} onClick={() => setAction("edit")}>編輯負責人／期限</button>
            {item.status !== "BLOCKED" && <button type="button" disabled={busy} onClick={() => setAction("block")}>標記受阻</button>}
            <button type="button" disabled={busy} onClick={() => setAction("complete")}>填寫結果並結案</button>
          </>}
          {item.status === "DONE" && <button type="button" disabled={busy} onClick={() => setAction("reopen")}>重新開啟</button>}
        </div>
      )}
      {mode && (
        <form className="wb-form" onSubmit={submit} aria-label={actionLabels[mode]}>
          {showOwner && <div className="wb-fields">
            <label>確認負責人<input type="text" required maxLength={120} value={owner} onChange={(event) => setOwner(event.target.value)} placeholder="請手動輸入負責人" /></label>
            <label>確認期限（選填）<input type="date" value={date} onChange={(event) => setDate(event.target.value)} /></label>
          </div>}
          {mode !== "approve" && (
            <label>{mode === "complete" ? "處理結果（必填）" : mode === "block" ? "受阻原因（必填）" : "備註（選填）"}
              <textarea required={mandatoryNote} rows={2} maxLength={1000} value={note} onChange={(event) => setNote(event.target.value)} />
            </label>
          )}
          {mode === "approve" && <p>確認後才會建立並追蹤任務，不會代發通知。</p>}
          <div className="wb-actions">
            <button type="submit" className="wb-primary" disabled={busy || Boolean(error?.stale)}>{busy ? "儲存中…" : actionLabels[mode]}</button>
            {mode === "approve"
              ? <button type="button" disabled={busy} onClick={() => setAction("dismiss")}>不交辦</button>
              : <button type="button" disabled={busy} onClick={() => setAction(pending ? "approve" : null)}>返回</button>}
          </div>
        </form>
      )}
      {error && <div className="wb-message" role="alert">
        <span>{error.message}</span>
        {error.stale && <button type="button" onClick={() => { setError(null); onRefresh(); }}>重新載入工作</button>}
      </div>}

      <details className="wb-history" onToggle={(event) => { if (event.currentTarget.open) void loadHistory(); }}>
        <summary>查看異動紀錄</summary>
        {historyLoading && <p role="status">正在載入異動紀錄…</p>}
        {historyError && <p role="alert">{historyError}</p>}
        {history.length > 0 && <ol>
          {history.map((entry) => (
            <li key={entry.version}>
              <time dateTime={entry.occurred_at}>{inTaipei(entry.occurred_at)}</time>
              <strong>{actionLabels[entry.action.toLowerCase() as Action] ?? (entry.to_status === "PENDING" ? "秘書提交建議" : statusLabels[entry.to_status])}</strong>
              <span>{entry.from_status ? `${statusLabels[entry.from_status]} → ` : ""}{statusLabels[entry.to_status]}</span>
              {entry.actor === "OPS" && <span>管理者</span>}
              {(entry.owner_name || entry.due_date) && <p>{entry.owner_name || "未指定負責人"} · {entry.due_date || "未指定期限"}</p>}
              {entry.note && <p>{entry.note}</p>}
            </li>
          ))}
        </ol>}
        {older && <p>此處顯示最近 50 筆異動。</p>}
      </details>
    </article>
  );
}

export default function Workbench({ apiBase, token, requestedItem }: {
  apiBase: string;
  token: string;
  requestedItem: string | null;
}) {
  const [filter, setFilter] = useState<Filter>("ALL");
  const [page, setPage] = useState(0);
  const [requestVersion, setRequestVersion] = useState(0);
  const [result, setResult] = useState<WorkPage | null>(null);
  const [featured, setFeatured] = useState<WorkItem | null>(null);
  const [listError, setListError] = useState("");
  const [featuredError, setFeaturedError] = useState("");
  const [notice, setNotice] = useState("");
  const requestKey = `${filter}:${page}:${requestVersion}`;
  const [loaded, setLoaded] = useState("");
  const inFlight = loaded !== requestKey;
  const today = taipeiDay();

  useEffect(() => {
    const controller = new AbortController();
    const search = new URLSearchParams({ limit: String(pageSize), offset: String(page * pageSize) });
    if (filter !== "ALL") search.set("status", filter);
    const options = { headers: { "X-Ops-Token": token }, signal: controller.signal, cache: "no-store" as const };
    async function loadList() {
      try {
        const response = await fetch(`${apiBase}/api/workbench?${search}`, options);
        if (!response.ok) fail(response, "工作清單暫時無法載入。");
        const payload: WorkPage = await response.json();
        if (!controller.signal.aborted) {
          setResult(payload);
          setListError("");
        }
      } catch (caught) {
        if (!controller.signal.aborted) {
          setListError(caught instanceof Error ? caught.message : "工作清單暫時無法載入。");
          setResult(null);
        }
      } finally {
        if (!controller.signal.aborted) setLoaded(requestKey);
      }
    }
    async function loadFeatured(id: string) {
      try {
        const response = await fetch(`${apiBase}/api/workbench/items/${encodeURIComponent(id)}`, options);
        if (!response.ok) fail(response, response.status === 404 ? "找不到這筆連結的工作。" : "連結的工作目前無法載入。");
        const item: WorkItem = await response.json();
        if (!controller.signal.aborted) {
          setFeatured(item);
          setFeaturedError("");
        }
      } catch (caught) {
        if (!controller.signal.aborted) {
          setFeatured(null);
          setFeaturedError(caught instanceof Error ? caught.message : "連結的工作目前無法載入。");
        }
      }
    }
    void loadList();
    if (requestedItem) void loadFeatured(requestedItem);
    return () => controller.abort();
  }, [apiBase, token, requestKey, filter, page, requestedItem]);

  function refresh() { setRequestVersion((version) => version + 1); }

  async function getDetails(id: string) {
    const response = await fetch(`${apiBase}/api/workbench/items/${encodeURIComponent(id)}`, {
      headers: { "X-Ops-Token": token }, cache: "no-store",
    });
    if (!response.ok) fail(response, "異動紀錄暫時無法載入。");
    return await response.json() as WorkItem;
  }

  async function change(item: WorkItem, action: Action, changes: Changes) {
    const response = await fetch(`${apiBase}/api/workbench/items/${encodeURIComponent(item.id)}`, {
      method: "PATCH",
      headers: { "X-Ops-Token": token, "Content-Type": "application/json" },
      body: JSON.stringify({ action, expected_version: item.version, ...changes }),
    });
    if (!response.ok) fail(response, "工作沒有儲存，請重試。");
    const updated: WorkItem = await response.json();
    if (requestedItem === updated.id) setFeatured(updated);
    setNotice(`「${updated.title}」已更新為「${statusLabels[updated.status]}」。`);
    refresh();
  }

  const items = sortItems((result?.items ?? []).filter((item) => item.id !== featured?.id), today);
  const counts = result?.counts;

  return (
    <section className="workbench" aria-labelledby="workbench-heading">
      <header className="wb-intro">
        <div>
          <p className="eyebrow">HUODA WORKBENCH</p>
          <h2 id="workbench-heading">工作台</h2>
          <p>先看需要決定的事。你確認交辦後，才在這裡追負責人、期限和結果。</p>
        </div>
        <button type="button" onClick={refresh} disabled={inFlight}>重新整理</button>
      </header>
      {notice && <p className="notice" role="status">{notice}</p>}
      {requestedItem && <div className="wb-highlight" aria-label="LINE 簡報連結的事項">
        {featured
          ? <WorkCard key={`${featured.id}-${featured.version}`} item={featured} today={today} featured onMutate={change} onRefresh={refresh} onDetails={getDetails} />
          : <p className="wb-empty" role={featuredError ? "alert" : "status"}>{featuredError || "正在載入 LINE 連結的事項…"}</p>}
      </div>}
      <div className="wb-filters" role="group" aria-label="依工作狀態篩選">
        {(["ALL", ...statuses] as const).map((status) => (
          <button key={status} type="button" aria-pressed={filter === status} onClick={() => { setFilter(status); setPage(0); }}>
            {status === "ALL" ? "全部" : statusLabels[status]}
            {status !== "ALL" && counts?.[status] !== undefined && <span>{counts[status]}</span>}
          </button>
        ))}
      </div>
      <div className="wb-list" aria-busy={inFlight}>
        {inFlight ? <p className="wb-empty" role="status">正在載入工作…</p>
          : listError ? <p className="wb-empty" role="alert">{listError}</p>
          : items.length ? items.map((item) => (
            <WorkCard key={`${item.id}-${item.version}`} item={item} today={today} onMutate={change} onRefresh={refresh} onDetails={getDetails} />
          )) : <p className="wb-empty">{featured && result?.items.length ? "本頁沒有其他事項。" : emptyLabels[filter]}</p>}
      </div>
      {(page > 0 || result?.has_more) && (
        <div className="wb-pagination" aria-label="工作清單分頁">
          <button type="button" disabled={page === 0 || inFlight} onClick={() => setPage((value) => value - 1)}>上一頁</button>
          <span>第 {page + 1} 頁</span>
          <button type="button" disabled={!result?.has_more || inFlight} onClick={() => setPage((value) => value + 1)}>下一頁</button>
        </div>
      )}
    </section>
  );
}
