import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { connectTaskStream, type SseReadyState, type TaskStreamEvent } from '@/lib/sse';

type Listener = (event: TaskStreamEvent) => void;
type Subscribe = (listener: Listener) => () => void;
const SubscribeContext = createContext<Subscribe | null>(null);
const StatusContext = createContext<SseReadyState>('connecting');

// AuthGate remounts this provider on account changes. Nothing is shared across sessions.
export function TaskStreamProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const [status, setStatus] = useState<SseReadyState>('connecting');
  const [listeners] = useState(() => new Set<Listener>());
  const subscribe = useCallback<Subscribe>((listener) => {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
  }, [listeners]);

  useEffect(() => {
    let opened = false;
    return connectTaskStream((event) => {
      for (const listener of listeners) listener(event);
      // Routes that are not mounted missed this event. Recheck them on return.
      void qc.invalidateQueries({ queryKey: ['tasks'], type: 'inactive', refetchType: 'none' });
      if (event.type === 'update' && event.task.status === 'done') {
        void qc.invalidateQueries({ queryKey: ['articles'] });
      }
    }, (next) => {
      setStatus(next);
      if (next === 'open') {
        if (opened) void qc.invalidateQueries({ queryKey: ['tasks'] });
        opened = true;
      }
    });
  }, [listeners, qc]);

  return (
    <SubscribeContext.Provider value={subscribe}>
      <StatusContext.Provider value={status}>{children}</StatusContext.Provider>
    </SubscribeContext.Provider>
  );
}

export function useTaskSubscription() {
  const subscribe = useContext(SubscribeContext);
  if (!subscribe) throw new Error('TaskStreamProvider missing');
  return subscribe;
}

export function useSseStatus() {
  return useContext(StatusContext);
}
