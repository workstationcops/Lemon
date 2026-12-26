import {Card} from '@astryxdesign/core/Card';
import {CheckboxList, CheckboxListItem} from '@astryxdesign/core/CheckboxList';
import {Text} from '@astryxdesign/core/Text';
import {formatDay, formatInr} from '../lib/constants';
import type {FounderInboxItem} from '../lib/types';

interface SameQuestionListProps {
  bills: FounderInboxItem[];
  tickedIds: string[];
  isDisabled: boolean;
  onChangeTicked: (ids: string[]) => void;
}

/** The other bills with the very same question. One answer settles the ticked ones too. */
export function SameQuestionList({
  bills,
  tickedIds,
  isDisabled,
  onChangeTicked,
}: SameQuestionListProps) {
  return (
    <Card variant="muted" padding={4}>
      <CheckboxList
        label={
          bills.length === 1
            ? '1 more bill has the same question'
            : `${bills.length} more bills have the same question`
        }
        description="Your answer goes to the ticked bills too. Each one can be undone later."
        density="compact"
        isDisabled={isDisabled}
        value={tickedIds}
        onChange={onChangeTicked}>
        {bills.map((bill) => {
          const payload = bill.action_payload || {};
          const details = [
            String(payload.invoice_no || ''),
            payload.invoice_date ? formatDay(String(payload.invoice_date)) : '',
          ].filter(Boolean);
          return (
            <CheckboxListItem
              key={bill.id}
              value={bill.id}
              label={String(payload.vendor_name || bill.title)}
              description={
                <Text type="supporting" color="secondary">
                  {details.join(' · ')}
                </Text>
              }
              endContent={
                <Text weight="medium" hasTabularNumbers>
                  {formatInr(String(payload.total_amount || ''))}
                </Text>
              }
            />
          );
        })}
      </CheckboxList>
    </Card>
  );
}
