import {useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';

interface SampleModeBannerProps {
  isSampleCompany: boolean;
  sampleEntriesCount: number;
  isLeavingSample: boolean;
  isRemovingSampleEntries: boolean;
  onLeaveSample: () => void;
  onRemoveSampleEntries: () => void;
}

export function SampleModeBanner({
  isSampleCompany,
  sampleEntriesCount,
  isLeavingSample,
  isRemovingSampleEntries,
  onLeaveSample,
  onRemoveSampleEntries,
}: SampleModeBannerProps) {
  const [confirmRemoveOpen, setConfirmRemoveOpen] = useState(false);

  if (isSampleCompany) {
    return (
      <Banner
        status="info"
        container="section"
        collapsible={false}
        title="You are exploring the sample clothing brand — your own books are untouched"
        description="This sample brand lives in its own separate company. Your real bills, sales and audit history stay exactly as you left them."
        endContent={
          <Button
            label="Back to my business"
            variant="secondary"
            size="sm"
            isLoading={isLeavingSample}
            onClick={onLeaveSample}
          />
        }
      />
    );
  }

  if (sampleEntriesCount > 0) {
    return (
      <>
        <Banner
          status="warning"
          container="section"
          collapsible={false}
          title={`${sampleEntriesCount} old sample ${
            sampleEntriesCount === 1 ? 'entry is' : 'entries are'
          } mixed into your business`}
          description="Older versions added sample bills and sales next to your own books. You can remove just those sample entries — your own bills, sales and audit history stay untouched."
          endContent={
            <Button
              label="Remove the sample entries"
              variant="secondary"
              size="sm"
              isLoading={isRemovingSampleEntries}
              onClick={() => setConfirmRemoveOpen(true)}
            />
          }
        />
        <AlertDialog
          isOpen={confirmRemoveOpen}
          onOpenChange={(open) => {
            if (!open && !isRemovingSampleEntries) {
              setConfirmRemoveOpen(false);
            }
          }}
          title="Remove the old sample entries?"
          description={`This removes ${sampleEntriesCount} sample ${
            sampleEntriesCount === 1 ? 'entry' : 'entries'
          } from this company only. An automatic backup is saved first, and your own bills, sales and audit history are kept.`}
          actionLabel="Remove sample entries"
          cancelLabel="Keep everything"
          actionVariant="destructive"
          isActionLoading={isRemovingSampleEntries}
          onAction={() => {
            setConfirmRemoveOpen(false);
            onRemoveSampleEntries();
          }}
        />
      </>
    );
  }

  return null;
}
