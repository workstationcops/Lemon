import {Button} from '@astryxdesign/core/Button';
import {List, ListItem} from '@astryxdesign/core/List';
import {HStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {formatDay, formatInr} from '../lib/constants';
import type {FounderInboxItem} from '../lib/types';
import {AppDialog} from './AppDialog';

interface BulkApproveDialogProps {
  bills: FounderInboxItem[];
  isOpen: boolean;
  isApproving: boolean;
  onApprove: () => void;
  onClose: () => void;
}

/** One look at every bill before a single yes saves them all. */
export function BulkApproveDialog({
  bills,
  isOpen,
  isApproving,
  onApprove,
  onClose,
}: BulkApproveDialogProps) {
  const billWord = bills.length === 1 ? 'bill' : 'bills';
  return (
    <AppDialog
      title={`Approve ${bills.length} clean ${billWord}?`}
      subtitle="The totals add up on each one. Check that the amounts match your bills."
      isOpen={isOpen}
      onClose={() => {
        if (!isApproving) {
          onClose();
        }
      }}
      width={520}
      footer={
        <HStack gap={2} hAlign="end">
          <Button label="Cancel" variant="ghost" isDisabled={isApproving} onClick={onClose} />
          <Button
            label={`Approve ${bills.length} ${billWord}`}
            variant="primary"
            isLoading={isApproving}
            onClick={onApprove}
          />
        </HStack>
      }>
      <List density="compact" hasDividers edge="flush">
        {bills.map((bill) => {
          const payload = bill.action_payload || {};
          const day = payload.invoice_date ? formatDay(String(payload.invoice_date)) : '';
          return (
            <ListItem
              key={bill.id}
              label={String(payload.vendor_name || bill.title)}
              description={[String(payload.invoice_no || ''), day].filter(Boolean).join(' · ')}
              endContent={
                payload.total_amount ? (
                  <Text weight="medium">{formatInr(String(payload.total_amount))}</Text>
                ) : undefined
              }
            />
          );
        })}
      </List>
      <Text type="supporting" color="secondary">
        Bills with a problem or a question stay in To-Do.
      </Text>
    </AppDialog>
  );
}
