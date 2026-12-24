import {useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {DateInput} from '@astryxdesign/core/DateInput';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import type {ISODateString} from '@astryxdesign/core/utils';
import {GmailSignIn} from '../features/setup/GmailSignIn';
import {StatusText} from './StatusText';
import {currentFilingPeriod, defaultMailPeriodSelection, periodLabel} from '../lib/mailPeriods';
import type {GmailAccountInfo} from '../lib/types';

interface GmailConnectCardProps {
  accounts: GmailAccountInfo[];
  filingMonthLabel?: string;
  currentMonthLabel?: string;
  isBusy: boolean;
  onAsk: (prompt: string) => void;
  onOpenSetup: () => void;
}

/** Connect one or more Gmail inboxes and fetch any GST period without leaving chat. */
export function GmailConnectCard({
  accounts,
  filingMonthLabel,
  currentMonthLabel,
  isBusy,
  onAsk,
  onOpenSetup,
}: GmailConnectCardProps) {
  const [added, setAdded] = useState<string[]>([]);
  const [pickingDates, setPickingDates] = useState(false);
  const initialRange = defaultMailPeriodSelection();
  const [dateFrom, setDateFrom] = useState(initialRange.dateFrom);
  const [dateTo, setDateTo] = useState(initialRange.dateTo);
  const [dateError, setDateError] = useState('');

  const names = [
    ...new Set([...accounts.map((acc) => acc.email_address || acc.alias || 'Gmail inbox'), ...added]),
  ];
  const hasInbox = names.length > 0;
  const resolvedFilingLabel = filingMonthLabel || periodLabel(currentFilingPeriod());

  function submitCustomRange() {
    if (!dateFrom || !dateTo) {
      setDateError('Pick both a start date and an end date.');
      return;
    }
    if (dateFrom > dateTo) {
      setDateError('The start date must be on or before the end date.');
      return;
    }
    setDateError('');
    setPickingDates(false);
    onAsk(`Fetch bills from Gmail from ${dateFrom} to ${dateTo}`);
  }

  return (
    <Card padding={4} variant="muted" width={620} maxWidth="100%">
      <VStack gap={3}>
        {names.map((name) => (
          <HStack key={name} gap={2} vAlign="center">
            <StatusDot variant="success" label="Connected" />
            <Text>{name}</Text>
          </HStack>
        ))}
        {hasInbox && (
          <VStack gap={2}>
            <HStack gap={2} wrap="wrap">
              <Button
                label={`Bring in ${resolvedFilingLabel} bills`}
                variant="primary"
                size="sm"
                isDisabled={isBusy}
                onClick={() => onAsk(`Fetch ${resolvedFilingLabel} GST bills from Gmail`)}
              />
              {currentMonthLabel && currentMonthLabel === resolvedFilingLabel ? (
                <Button
                  label="Previous month"
                  variant="secondary"
                  size="sm"
                  isDisabled={isBusy}
                  onClick={() => onAsk('Fetch last month GST bills from Gmail')}
                />
              ) : (
                <Button
                  label={currentMonthLabel ? `${currentMonthLabel} so far` : 'This month so far'}
                  variant="secondary"
                  size="sm"
                  isDisabled={isBusy}
                  onClick={() => onAsk('Fetch this month GST bills from Gmail')}
                />
              )}
              <Button
                label="This quarter"
                variant="secondary"
                size="sm"
                isDisabled={isBusy}
                onClick={() => onAsk("Fetch this quarter's bills from Gmail")}
              />
              <Button
                label={pickingDates ? 'Hide dates' : 'Pick dates'}
                variant="ghost"
                size="sm"
                isDisabled={isBusy}
                onClick={() => {
                  setDateError('');
                  setPickingDates((prev) => !prev);
                }}
              />
              <Button label="Manage in Setup" variant="ghost" size="sm" onClick={onOpenSetup} />
            </HStack>

            {pickingDates && (
              <VStack gap={1.5}>
                <HStack gap={2} vAlign="end" wrap="wrap">
                  <DateInput
                    label="From"
                    value={(dateFrom || undefined) as ISODateString | undefined}
                    onChange={(v) => {
                      setDateError('');
                      setDateFrom(v ?? '');
                    }}
                  />
                  <DateInput
                    label="To"
                    value={(dateTo || undefined) as ISODateString | undefined}
                    onChange={(v) => {
                      setDateError('');
                      setDateTo(v ?? '');
                    }}
                  />
                  <Button
                    label="Fetch"
                    variant="primary"
                    size="sm"
                    isDisabled={isBusy}
                    onClick={submitCustomRange}
                  />
                </HStack>
                {dateError && <StatusText variant="warning" label={dateError} />}
              </VStack>
            )}
          </VStack>
        )}
        <GmailSignIn
          hasInbox={hasInbox}
          onConnected={(emailAddress) =>
            setAdded((prev) => [...prev, emailAddress || `Gmail inbox ${prev.length + 1}`])
          }
        />
      </VStack>
    </Card>
  );
}
