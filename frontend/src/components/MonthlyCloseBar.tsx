import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Step, Stepper} from '@astryxdesign/core/Stepper';
import {Heading, Text} from '@astryxdesign/core/Text';
import {StatusText} from './StatusText';
import type {MonthlyCloseBarState, MonthlyCloseStep} from '../lib/types';

interface MonthlyCloseBarProps {
  closeBar: MonthlyCloseBarState;
  /** False when the page already has another button to press first. */
  isMainAction?: boolean;
  onSelectStep: (step: MonthlyCloseStep) => void;
}

function stepToStepperStatus(
  status: MonthlyCloseStep['status'],
): 'success' | 'warning' | 'error' | undefined {
  if (status === 'done') return 'success';
  if (status === 'error') return 'error';
  if (status === 'warning') return 'warning';
  return undefined;
}

export function MonthlyCloseBar({
  closeBar,
  isMainAction = true,
  onSelectStep,
}: MonthlyCloseBarProps) {
  const nextStep =
    closeBar.steps.find((s) => s.status !== 'done') ??
    closeBar.steps[closeBar.steps.length - 1];

  return (
    <Card variant="muted" padding={4}>
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={3}>Monthly Close — {closeBar.period_label}</Heading>
            <Text type="supporting" color="secondary">
              {closeBar.summary_text}
            </Text>
          </VStack>
          <HStack gap={2} vAlign="center" wrap="wrap">
            {closeBar.ready_for_ca && <StatusText variant="success" label="Ready for CA" />}
            {nextStep && (
              <Button
                label={
                  closeBar.ready_for_ca
                    ? 'Open CA pack'
                    : `Go to ${nextStep.step_number}. ${nextStep.label}`
                }
                variant={isMainAction && !closeBar.ready_for_ca ? 'primary' : 'secondary'}
                size="sm"
                onClick={() => onSelectStep(nextStep)}
              />
            )}
          </HStack>
        </HStack>

        <Stepper
          activeStep={closeBar.active_step_index}
          orientation="horizontal"
          density="compact"
          label={`Monthly close checklist for ${closeBar.period_label}`}
          horizontalOptions={{
            minimumStepWidth: 120,
            collapsedVariant: 'withLabelAndControls',
          }}
          onStepClick={(idx) => {
            const target = closeBar.steps[idx];
            if (target) {
              onSelectStep(target);
            }
          }}>
          {closeBar.steps.map((step) => (
            <Step
              key={step.key}
              step={step.step_index}
              label={`${step.step_number}. ${step.label}`}
              description={step.detail}
              status={stepToStepperStatus(step.status)}
            />
          ))}
        </Stepper>
      </VStack>
    </Card>
  );
}
