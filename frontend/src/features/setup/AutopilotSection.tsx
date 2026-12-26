import {useState} from 'react';
import {RadioList, RadioListItem} from '@astryxdesign/core/RadioList';
import {VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {saveCompanyRules} from '../../lib/api';
import type {AutonomyMode, BrandProfile, FxRule} from '../../lib/types';

interface AutopilotSectionProps {
  profile: BrandProfile;
  onSaved: () => Promise<void>;
}

/** How much Lemon does by itself, chosen once for the company. */
export function AutopilotSection({profile, onSaved}: AutopilotSectionProps) {
  const showToast = useToast();
  const [isBusy, setIsBusy] = useState(false);

  async function save(rules: {autonomy_mode?: AutonomyMode; fx_rule?: FxRule}) {
    setIsBusy(true);
    const res = await saveCompanyRules(rules);
    setIsBusy(false);
    showToast({
      body: res.ok ? 'Saved.' : res.error || 'Lemon could not save this. Try again.',
      type: res.ok ? 'info' : 'error',
      uniqueID: 'company-rules',
    });
    if (res.ok) {
      await onSaved();
    }
  }

  return (
    <VStack gap={4}>
      <VStack gap={1}>
        <Heading level={4}>How much Lemon does by itself</Heading>
        <Text color="secondary">
          Either way, Lemon stops a tampered bill, a wrong GST number, sums that do not add up and
          a bill you already have.
        </Text>
      </VStack>
      <RadioList
        label="How much Lemon does by itself"
        isLabelHidden
        value={profile.autonomy_mode ?? 'autopilot'}
        isDisabled={isBusy}
        onChange={(value) => void save({autonomy_mode: value as AutonomyMode})}>
        <RadioListItem
          value="autopilot"
          label="Autopilot"
          description="Books clear bills with a one-line reason and an Undo. Asks only when it needs an answer from you."
        />
        <RadioListItem
          value="strict"
          label="Strict review"
          description="Also asks before it books meals, bills in dollars, and GST of another state."
        />
      </RadioList>
      <RadioList
        label="Exchange rate for bills in dollars"
        value={profile.fx_rule ?? 'official'}
        isDisabled={isBusy}
        onChange={(value) => void save({fx_rule: value as FxRule})}>
        <RadioListItem value="official" label="The official rate on the date of the bill" />
        <RadioListItem
          value="bill"
          label="The rate printed on the bill"
          description="When a bill has no rate on it, Lemon uses the official one."
        />
      </RadioList>
    </VStack>
  );
}
