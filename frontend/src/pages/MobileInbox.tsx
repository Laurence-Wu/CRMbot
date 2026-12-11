import { useEffect, useRef, useState, type PointerEvent } from 'react';
import { ArrowRight, Inbox, RotateCcw, Terminal } from 'lucide-react';
import { api } from '../api';
import { BotMarkdown } from '../components/BotMarkdown';
import { CommandComposer, normalizeCommandLeader, type CommandCompletion } from '../components/CommandComposer';

const holdMs = 500;
const doubleGapMs = 320;
const swipePx = 56;
const tapSlopPx = 12;
// The project reads mirror PreviewCommand in backend/app/mobile_preview.py. Clearing runs on the device.
const previewCommands: CommandCompletion[] = [
  { insert: '/inbox', display: '/inbox', desc: '打开项目收件箱' },
  { insert: '/topics', display: '/topics', desc: '查看项目议题' },
  { insert: '/topic ', display: '/topic <编号>', desc: '按编号查看议题详情' },
  { insert: '/search ', display: '/search <关键词>', desc: '在项目内搜索英文关键词' },
  { insert: '/clear', display: '/clear', desc: '清空此命令面板' },
];
const previewCommandPattern = /^(?:\/inbox|\/topics|\/topic [0-9]{1,6}|\/search [A-Za-z0-9 -]{1,40})$/;
const previewCommandHint = '可用命令为 /inbox、/topics、/topic 加 1 至 6 位数字、/search 加英文关键词，或 /clear。';
const gestures = {
  tap: { label: '单击', instruction: '轻点一次打开收件箱' },
  double: { label: '双击', instruction: '快速轻点两次，间隔不超过 320 毫秒' },
  hold: { label: '长按', instruction: '按住至少 500 毫秒，然后松手' },
  swipe: { label: '右滑', instruction: '从卡片内向右滑动至少 56 像素' },
} as const;
type Gesture = keyof typeof gestures;
type Touch = { id: number; x: number; y: number; start: number; travel: number };

export function MobileInbox() {
  const [gesture, setGesture] = useState<Gesture>('tap');
  const [state, setState] = useState<'ready' | 'loading' | 'done' | 'error'>('ready');
  const [reply, setReply] = useState('');
  const [hint, setHint] = useState('');
  const [commandOpen, setCommandOpen] = useState(false);
  const [commandInput, setCommandInput] = useState('');
  const [commandHistory, setCommandHistory] = useState<string[]>([]);
  const [commandReply, setCommandReply] = useState('');
  const [commandError, setCommandError] = useState('');
  const [commandBusy, setCommandBusy] = useState(false);
  const [commandRevision, setCommandRevision] = useState(0);
  const touch = useRef<Touch | null>(null);
  const lastTap = useRef(0);
  const tapExpiry = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pending = useRef(false);
  const activeCommand = useRef<symbol | null>(null);

  function clearTap() {
    lastTap.current = 0;
    if (tapExpiry.current) clearTimeout(tapExpiry.current);
    tapExpiry.current = null;
  }

  useEffect(() => () => {
    if (tapExpiry.current) clearTimeout(tapExpiry.current);
  }, []);

  function reset() {
    touch.current = null;
    clearTap();
    setState('ready');
    setReply('');
    setHint('');
  }

  async function openInbox() {
    if (pending.current) return;
    pending.current = true;
    clearTap();
    setHint('');
    setState('loading');
    try {
      const result = await api.runAgentCommand('/inbox');
      setReply(result.reply);
      setState('done');
    } catch (error) {
      setState('error');
      setHint(error instanceof Error ? error.message : '收件箱读取失败');
    } finally {
      pending.current = false;
    }
  }

  async function runCommand(draft: string) {
    const command = normalizeCommandLeader(draft.trim());
    if (command === '/clear') {
      activeCommand.current = null;
      setCommandBusy(false);
      setCommandInput('');
      setCommandHistory([]);
      setCommandReply('');
      setCommandError('');
      setCommandRevision(revision => revision + 1);
      return;
    }
    if (activeCommand.current) return;
    if (!previewCommandPattern.test(command)) {
      setCommandError(previewCommandHint);
      return;
    }
    setCommandReply('');
    const request = Symbol();
    activeCommand.current = request;
    setCommandBusy(true);
    setCommandError('');
    try {
      const result = await api.runAgentCommand(command);
      if (activeCommand.current !== request) return;
      setCommandReply(result.reply);
      setCommandHistory(history => [...history, command].slice(-20));
      setCommandInput(current => current === commandInput ? '' : current);
    } catch {
      if (activeCommand.current === request) setCommandError('读取失败，请重试。');
    } finally {
      if (activeCommand.current === request) {
        activeCommand.current = null;
        setCommandBusy(false);
      }
    }
  }

  function start(event: PointerEvent<HTMLButtonElement>) {
    if (!event.isPrimary || event.button !== 0 || pending.current) return;
    touch.current = {id: event.pointerId, x: event.clientX, y: event.clientY, start: performance.now(), travel: 0};
    event.currentTarget.setPointerCapture(event.pointerId);
  }

  function move(event: PointerEvent<HTMLButtonElement>) {
    const t = touch.current;
    if (t?.id !== event.pointerId) return;
    t.travel = Math.max(t.travel, Math.hypot(event.clientX - t.x, event.clientY - t.y));
  }

  function finish(event: PointerEvent<HTMLButtonElement>) {
    const first = touch.current;
    if (first?.id !== event.pointerId) return;
    touch.current = null;
    const now = performance.now();
    const elapsed = now - first.start;
    const dx = event.clientX - first.x;
    const dy = event.clientY - first.y;
    const still = Math.max(first.travel, Math.hypot(dx, dy)) <= tapSlopPx;
    if (gesture === 'swipe') {
      if (dx >= swipePx && Math.abs(dy) <= dx / 2) void openInbox();
      return;
    }
    if (!still) {
      clearTap();
      setHint('');
      return;
    }
    if (gesture === 'hold') {
      if (elapsed >= holdMs) void openInbox();
      return;
    }
    if (elapsed >= holdMs) return;
    if (gesture === 'tap' || (lastTap.current && now - lastTap.current <= doubleGapMs)) {
      void openInbox();
    } else {
      clearTap();
      lastTap.current = now;
      setHint('再点一次');
      tapExpiry.current = setTimeout(() => {
        lastTap.current = 0;
        setHint('');
      }, doubleGapMs);
    }
  }

  return (
    <main className="mobile-inbox mx-auto flex min-h-dvh max-w-lg flex-col text-[#eef3ef]">
      <header className="flex items-center justify-between border-b border-[#303738] pb-5">
        <div className="flex items-center gap-3">
          <Inbox className="h-7 w-7 text-[#c1eca4]" aria-hidden />
          <div>
            <h1 className="text-lg font-semibold">CRMbot</h1>
            <p className="text-xs text-[#a1ada7]">手机手势测试</p>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            aria-expanded={commandOpen}
            aria-controls="mobile-command-panel"
            onClick={() => setCommandOpen(open => !open)}
            className="inline-flex min-h-11 items-center gap-1.5 rounded-lg border border-[#394343] bg-[#222829] px-3 text-sm aria-expanded:border-[#76996d] aria-expanded:text-[#c1eca4]"
          >
            <Terminal className="h-4 w-4" aria-hidden />
            命令
          </button>
          <button type="button" aria-label="重置" id="mobile-reset" disabled={state === 'loading'}
            onClick={reset} className="flex h-11 w-11 items-center justify-center rounded-lg border border-[#394343] bg-[#222829]">
            <RotateCcw className="h-4 w-4" aria-hidden />
          </button>
        </div>
      </header>
      <section id="mobile-command-panel" aria-label="预览命令" hidden={!commandOpen} className="mt-5 min-w-0">
        {commandOpen && (
          <CommandComposer
            value={commandInput}
            onChange={value => {
              setCommandInput(value);
              setCommandError('');
            }}
            onSubmit={() => runCommand(commandInput)}
            history={commandHistory}
            busy={commandBusy && commandInput.trim() !== '/clear'}
            resetRevision={commandRevision}
            label="输入预览命令"
            placeholder="输入 / 查看命令"
            submitLabel="执行"
            commands={previewCommands}
          />
        )}
        <p role="status" className="mt-2 text-sm text-[#b5c2b8] empty:mt-0">
          {commandBusy ? '正在读取项目…' : commandError}
        </p>
        {commandReply && (
          <article aria-label="CRMbot 命令回复" className="mt-3 rounded-xl border border-[#394343] bg-[#191f20] p-4 text-sm leading-relaxed">
            <BotMarkdown text={commandReply} />
          </article>
        )}
      </section>
      <section className="mt-7" aria-labelledby="mobile-intent">
        <h2 id="mobile-intent" className="text-2xl font-semibold tracking-tight">打开项目收件箱</h2>
        <fieldset className="mt-5">
          <legend className="text-xs font-medium text-[#aeb9b4]">切换手势</legend>
          <div className="mt-2 grid grid-cols-4 gap-1 rounded-lg border border-[#394343] p-1">
            {(Object.keys(gestures) as Gesture[]).map(key => (
              <label key={key} className="relative cursor-pointer">
                <input type="radio" name="gesture" value={key} checked={gesture === key} disabled={state === 'loading'}
                  onChange={() => { reset(); setGesture(key); }} className="peer sr-only" />
                <span className="flex min-h-11 items-center justify-center rounded-md px-1 py-2.5 text-center text-sm text-[#bbc4bf] peer-checked:bg-[#c1eca4] peer-checked:font-semibold peer-checked:text-[#18241a] peer-focus-visible:ring-2 peer-focus-visible:ring-white">
                  {gestures[key].label}
                </span>
              </label>
            ))}
          </div>
        </fieldset>
        <button type="button" id="mobile-inbox-target" data-hold-ms={holdMs} data-double-gap-ms={doubleGapMs}
          data-swipe-px={swipePx} data-gesture={gesture} disabled={state === 'loading'}
          onPointerDown={start} onPointerMove={move} onPointerUp={finish} onPointerCancel={() => {touch.current = null; clearTap(); setHint('');}}
          onContextMenu={event => event.preventDefault()} onClick={event => { if (event.detail === 0) void openInbox(); }}
          aria-describedby="mobile-instruction" className="mobile-inbox-target mt-8 flex min-h-32 w-full select-none items-center justify-between gap-3 rounded-xl border border-[#76996d] bg-[#25352a] p-5 text-left [-webkit-touch-callout:none]">
          <span>
            <span className="block text-base font-semibold">项目收件箱</span>
            <span id="mobile-instruction" className="mt-1 block text-xs text-[#c2cebf]">{gestures[gesture].instruction}</span>
          </span>
          <ArrowRight className="h-5 w-5 shrink-0 text-[#c1eca4]" aria-hidden />
        </button>
        <p id="mobile-result-status" role="status" data-state={state} className="mt-3 min-h-6 text-sm text-[#b5c2b8]">
          {state === 'loading' ? '正在读取收件箱…' : state === 'done' ? '已打开项目收件箱' : hint}
        </p>
        {reply && (
          <article aria-label="CRMbot 收件箱回复" id="mobile-reply"
            className="mt-3 rounded-xl border border-[#394343] bg-[#191f20] p-4 text-sm leading-relaxed">
            <BotMarkdown text={reply} />
          </article>
        )}
      </section>
    </main>
  );
}
