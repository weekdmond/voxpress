import type { Task } from '@/types/api';

export type TaskStreamEvent =
  | { type: 'update'; task: Task }
  | { type: 'create'; task: Task }
  | { type: 'remove'; task: { id: string } };

const SSE_BASE = import.meta.env.VITE_SSE_BASE || '';
const USE_MOCK = import.meta.env.VITE_USE_MOCK === 'true';

export function connectTaskStream(
  onEvent: (e: TaskStreamEvent) => void,
  onStatus: (status: SseReadyState) => void,
): () => void {
  if (USE_MOCK) {
    onStatus('open');
    return subscribeTasksMock(onEvent);
  }
  const es = new EventSource(`${SSE_BASE}/api/tasks/stream`, { withCredentials: true });
  es.onopen = () => onStatus('open');
  es.onerror = () => onStatus(es.readyState === EventSource.CONNECTING ? 'connecting' : 'closed');
  const mk = (type: 'update' | 'create' | 'remove') => (ev: MessageEvent) => {
    let task;
    try {
      task = JSON.parse(ev.data);
    } catch {
      return;
    }
    onEvent({ type, task } as TaskStreamEvent);
  };
  const handlers = (['update', 'create', 'remove'] as const).map(
    (type) => [`task.${type}`, mk(type) as EventListener] as const,
  );
  for (const [name, handler] of handlers) es.addEventListener(name, handler);
  return () => {
    es.onopen = es.onerror = null;
    for (const [name, handler] of handlers) es.removeEventListener(name, handler);
    es.close();
  };
}

// Mock SSE driver: advances tasks progress every 800ms.
import { mockStore } from '@/mocks/store';

function subscribeTasksMock(onEvent: (e: TaskStreamEvent) => void): () => void {
  const unsub = mockStore.subscribe(onEvent);
  // Send initial snapshot
  mockStore.getLiveTasks().forEach((task) => onEvent({ type: 'update', task }));
  return unsub;
}

export type SseReadyState = 'connecting' | 'open' | 'closed';
