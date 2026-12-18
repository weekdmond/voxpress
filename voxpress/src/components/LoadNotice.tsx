import type { ReactNode } from 'react';
import { Box, Button, Col, Icon, Row } from '@/components/primitives';

export function LoadingNotice() {
  return <p role="status" style={{ color: 'var(--vp-ink-3)' }}>加载中…</p>;
}

export function LoadNotice({ title, detail, onRetry, children }: {
  title: string;
  detail?: string;
  onRetry?: () => void;
  children?: ReactNode;
}) {
  return (
    <Box role="alert">
      <Row between wrap>
        <Col gap={6}>
          <strong>{title}</strong>
          <p style={{ color: 'var(--vp-ink-2)', fontSize: 13 }}>
            {detail ?? '请检查网络连接，或稍后重试。'}
          </p>
        </Col>
        {onRetry && (
          <Button onClick={onRetry} icon={<Icon name="refresh" />} variant="primary">重试</Button>
        )}
        {children}
      </Row>
    </Box>
  );
}
