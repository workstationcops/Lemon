import {useCallback, useEffect, useRef, useState} from 'react';
import {AspectRatio} from '@astryxdesign/core/AspectRatio';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Markdown, type MarkdownComponents} from '@astryxdesign/core/Markdown';
import {Spinner} from '@astryxdesign/core/Spinner';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {apiGet, apiPost} from '../lib/api';
import {answerMarkdown, formatInr} from '../lib/constants';
import type {BrowserTaskQuestion, BrowserTaskView} from '../lib/types';
import {AgentProcessTrace} from './AgentProcessTrace';

const LOOK_EVERY_MS = 900;
const STEPS_SHOWN = 4;
const NEEDS_YOU_TITLE = 'Lemon needs you';

type Choice = 'allow' | 'always' | 'deny' | 'answer';

/** The answer quotes a website, so its links and pictures are shown as plain words. */
const PLAIN: MarkdownComponents = {
  link: ({children}) => <>{children}</>,
  image: ({alt}) => <>{alt}</>,
};

const BUTTONS: Record<BrowserTaskQuestion['kind'], Array<{label: string; choice: Choice}>> = {
  site: [
    {label: 'Allow', choice: 'allow'},
    {label: 'Always allow', choice: 'always'},
    {label: "Don't allow", choice: 'deny'},
  ],
  action: [
    {label: 'Allow', choice: 'allow'},
    {label: "Don't allow", choice: 'deny'},
  ],
  turn: [{label: 'Done, continue', choice: 'allow'}],
  question: [],
  more: [
    {label: 'Keep going', choice: 'allow'},
    {label: 'Stop here', choice: 'deny'},
  ],
};

interface BrowserTaskCardProps {
  taskId: string;
}

/** Lemon at work on a website: what it sees, what it did, and what it needs from the founder. */
export function BrowserTaskCard({taskId}: BrowserTaskCardProps) {
  const [task, setTask] = useState<BrowserTaskView | null>(null);
  const [isGone, setIsGone] = useState(false);
  const [text, setText] = useState('');
  const [isSending, setIsSending] = useState(false);
  const questionRef = useRef<HTMLElement | null>(null);
  const link = `/api/v1/browser/tasks/${encodeURIComponent(taskId)}`;

  const isOver = isGone || (task !== null && !['working', 'waiting'].includes(task.status));
  const question = isOver ? null : (task?.question ?? null);
  const questionId = question?.question_id ?? '';

  const take = useCallback((res: Awaited<ReturnType<typeof apiGet<BrowserTaskView>>>) => {
    if (res.data.task_id) {
      setTask(res.data);
    } else if (res.status === 422) {
      setIsGone(true);
    }
  }, []);

  useEffect(() => {
    if (isOver) {
      return;
    }
    let isLeft = false;
    let timer = 0;
    const look = async () => {
      const res = await apiGet<BrowserTaskView>(link);
      if (!isLeft) {
        take(res);
        timer = window.setTimeout(() => void look(), LOOK_EVERY_MS);
      }
    };
    void look();
    return () => {
      isLeft = true;
      window.clearTimeout(timer);
    };
  }, [isOver, link, take]);

  // The browser window can cover Lemon, so the tab itself says that it is waiting.
  useEffect(() => {
    if (!questionId) {
      return;
    }
    const before = document.title;
    document.title = NEEDS_YOU_TITLE;
    questionRef.current?.scrollIntoView({behavior: 'smooth', block: 'nearest'});
    return () => {
      document.title = before;
    };
  }, [questionId]);

  async function send(path: string, body: unknown = {}) {
    setIsSending(true);
    take(await apiPost<BrowserTaskView>(`${link}/${path}`, body));
    setIsSending(false);
  }

  function reply(choice: Choice) {
    void send('reply', {question_id: questionId, choice, text: text.trim()});
    setText('');
  }

  if (isGone && !task) {
    return (
      <Text type="supporting" color="secondary">
        This website task ended when Lemon was closed.
      </Text>
    );
  }

  const steps = task?.steps ?? [];
  const lastStep = steps[steps.length - 1];
  const busyWith = lastStep?.status === 'running' ? lastStep.title : 'Looking at the page';

  return (
    <VStack gap={3}>
      {!isOver && (
        <Card padding={4} variant="muted" width={560} maxWidth="100%">
          <VStack gap={3}>
            <HStack hAlign="between" vAlign="center" gap={2} wrap="wrap">
              <Text weight="semibold">{task?.website || 'Using the browser'}</Text>
              <HStack gap={1}>
                <Button
                  label="Show window"
                  variant="ghost"
                  size="sm"
                  onClick={() => void send('show')}
                />
                <Button
                  label="Stop"
                  variant="secondary"
                  size="sm"
                  onClick={() => void send('stop')}
                />
              </HStack>
            </HStack>

            {task && task.picture_number > 0 && (
              <AspectRatio ratio={16 / 9}>
                <img
                  src={`${link}/picture?n=${task.picture_number}`}
                  alt={`The browser window: ${task.page_title || task.website}`}
                  style={{objectFit: 'cover', objectPosition: 'top'}}
                />
              </AspectRatio>
            )}

            {question ? (
              <VStack ref={questionRef} gap={2}>
                <Text weight="semibold">{question.title}</Text>
                {question.detail && (
                  <Text type="supporting" color="secondary">
                    {question.detail}
                  </Text>
                )}
                {question.kind === 'question' ? (
                  <HStack gap={2} vAlign="end" wrap="wrap">
                    <TextInput
                      label="Your answer"
                      value={text}
                      onChange={setText}
                      width={280}
                    />
                    <Button
                      label="Send answer"
                      variant="primary"
                      size="sm"
                      isLoading={isSending}
                      isDisabled={!text.trim()}
                      onClick={() => reply('answer')}
                    />
                  </HStack>
                ) : (
                  <HStack gap={2} wrap="wrap">
                    {BUTTONS[question.kind].map((option, index) => (
                      <Button
                        key={option.choice}
                        label={option.label}
                        variant={index === 0 ? 'primary' : 'secondary'}
                        size="sm"
                        isDisabled={isSending}
                        onClick={() => reply(option.choice)}
                      />
                    ))}
                  </HStack>
                )}
              </VStack>
            ) : (
              <VStack gap={2}>
                {steps
                  .filter((step) => step.status !== 'running')
                  .slice(-STEPS_SHOWN)
                  .map((step) => (
                    <HStack key={step.id} gap={2} vAlign="center">
                      <StatusDot
                        variant={step.status === 'warning' ? 'warning' : 'success'}
                        label={step.status === 'warning' ? 'Did not work' : 'Done'}
                      />
                      <Text type="supporting">{step.title}</Text>
                    </HStack>
                  ))}
                <HStack gap={2} vAlign="center">
                  <Spinner size="sm" />
                  <Text type="supporting" color="secondary">
                    {busyWith}
                  </Text>
                </HStack>
              </VStack>
            )}
          </VStack>
        </Card>
      )}

      {isOver && task && (
        <>
          {steps.length > 0 && <AgentProcessTrace steps={steps} isStreaming={false} />}
          <Markdown density="compact" components={PLAIN}>
            {answerMarkdown(task.answer || 'This website task ended when Lemon was closed.')}
          </Markdown>
          <Text type="supporting" color="secondary">
            {task.status === 'done'
              ? 'Lemon read this on the website. Check anything important there yourself. '
              : ''}
            {`AI help for this: about ${formatInr(task.ai_cost_inr)}.`}
          </Text>
        </>
      )}
    </VStack>
  );
}
