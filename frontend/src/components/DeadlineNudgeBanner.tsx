import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {HStack} from '@astryxdesign/core/Stack';
import type {DeadlineNudgeItem} from '../lib/types';

interface DeadlineNudgeBannerProps {
  nudges: DeadlineNudgeItem[];
  isDismissing: boolean;
  onAction: (nudge: DeadlineNudgeItem) => void;
  onDismiss: (nudgeKey: string, mode: 'snooze_1d' | 'done_for_month') => void;
}

export function DeadlineNudgeBanner({
  nudges,
  isDismissing,
  onAction,
  onDismiss,
}: DeadlineNudgeBannerProps) {
  if (nudges.length === 0) {
    return null;
  }
  const primary = nudges[0];
  const extraCount = nudges.length - 1;
  const title =
    extraCount > 0
      ? `${primary.title} (+${extraCount} more upcoming)`
      : primary.title;

  return (
    <Banner
      status={primary.severity === 'warning' ? 'warning' : 'info'}
      collapsible={false}
      title={title}
      description={primary.description}
      endContent={
        <HStack gap={1.5} vAlign="center" wrap="wrap">
          <Button
            label={primary.action_label}
            variant="secondary"
            size="sm"
            onClick={() => onAction(primary)}
          />
          <Button
            label="Snooze 1 day"
            variant="ghost"
            size="sm"
            isDisabled={isDismissing}
            onClick={() => onDismiss(primary.nudge_key, 'snooze_1d')}
          />
          <Button
            label="Done"
            variant="ghost"
            size="sm"
            isDisabled={isDismissing}
            onClick={() => onDismiss(primary.nudge_key, 'done_for_month')}
          />
        </HStack>
      }
    />
  );
}
