import {useEffect, useRef, type ReactNode} from 'react';
import {Card} from '@astryxdesign/core/Card';
import {VStack} from '@astryxdesign/core/Stack';

/** Moves an answer into view when it appears: in a dialog it often lands below the visible part. */
export function ShownAnswer({children}: {children: ReactNode}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const isCalm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    ref.current?.scrollIntoView({block: 'nearest', behavior: isCalm ? 'auto' : 'smooth'});
  }, []);
  return <div ref={ref}>{children}</div>;
}

export function AnswerCard({children}: {children: ReactNode}) {
  return (
    <ShownAnswer>
      <Card padding={4} variant="muted">
        <VStack gap={2}>{children}</VStack>
      </Card>
    </ShownAnswer>
  );
}
