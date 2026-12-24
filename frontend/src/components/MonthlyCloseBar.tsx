import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {ProgressBar} from '@astryxdesign/core/ProgressBar';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Step, Stepper} from '@astryxdesign/core/Stepper';
import {Heading, Text} from '@astryxdesign/core/Text';
import {StatusText} from './StatusText';
import type {MonthlyCloseBarState, MonthlyCloseStep} from '../lib/types';

interface MonthlyCloseBarProps {
  closeBar: MonthlyCloseBarState;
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

export function MonthlyCloseBar({closeBar, onSelectStep}: MonthlyCloseBarProps) {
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
            <StatusText
              variant={closeBar.ready_for_ca ? 'success' : 'warning'}
              label={
                closeBar.ready_for_ca
                  ? 'Ready for CA'
                  : `${closeBar.completed_steps}/${closeBar.total_steps} closed`
              }
            />
            {nextStep && (
              <Button
                label={
                  closeBar.ready_for_ca
                    ? 'Open CA pack'
                    : `Go to ${nextStep.step_number}. ${nextStep.label}`
                }
                variant={closeBar.ready_for_ca ? 'secondary' : 'primary'}
                size="sm"
                onClick={() => onSelectStep(nextStep)}
              />
            )}
          </HStack>
        </HStack>

        <ProgressBar
          label={`Monthly close progress for ${closeBar.period_label}`}
          value={closeBar.completed_steps}
          max={closeBar.total_steps}
          variant={closeBar.ready_for_ca ? 'success' : 'accent'}
          hasValueLabel
          formatValueLabel={(val, max) => `${val} of ${max} done`}
        />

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
