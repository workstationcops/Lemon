import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {List, ListItem} from '@astryxdesign/core/List';
import {Spinner} from '@astryxdesign/core/Spinner';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import {readableSentence} from '../lib/constants';
import type {AgentTraceStep} from '../lib/types';

interface AgentProcessTraceProps {
  steps?: AgentTraceStep[];
  isStreaming: boolean;
}

export function AgentProcessTrace({steps = [], isStreaming}: AgentProcessTraceProps) {
  if (!isStreaming && steps.length === 0) {
    return null;
  }

  const activeStep = [...steps].reverse().find((s) => s.status === 'running') ?? steps[steps.length - 1];

  const stepList = (
    <List density="compact" hasDividers>
      {steps.map((step) => (
        <ListItem
          key={step.id}
          startContent={
            step.status === 'running' ? (
              <Spinner size="sm" />
            ) : (
              <StatusDot
                variant={
                  step.status === 'done'
                    ? 'success'
                    : step.status === 'warning'
                      ? 'warning'
                      : 'neutral'
                }
                label={step.status}
              />
            )
          }
          label={step.title}
          description={readableSentence(step.detail || '') || undefined}
        />
      ))}
    </List>
  );

  if (isStreaming) {
    return (
      <Card padding={3} variant="muted">
        <VStack gap={2}>
          <HStack gap={2} vAlign="center">
            <Spinner size="sm" />
            <Text type="supporting" weight="medium">
              {activeStep?.title || 'Working on your request…'}
            </Text>
          </HStack>
          {steps.length > 0 && stepList}
        </VStack>
      </Card>
    );
  }

  return (
    <Collapsible
      defaultIsOpen={false}
      trigger={
        <Text type="supporting" color="secondary" weight="medium">
          Show process ({steps.length} {steps.length === 1 ? 'step' : 'steps'})
        </Text>
      }>
      <VStack paddingBlockStart={2}>{stepList}</VStack>
    </Collapsible>
  );
}
