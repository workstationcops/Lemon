import {useEffect, useState} from 'react';
import {VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {getReadingRecord} from '../../lib/api';
import type {BrandProfile, ReadingRecord} from '../../lib/types';

/** "3 dates, 1 GST number", the most frequent first. */
function correctedText(corrected: Record<string, number>): string {
  return Object.entries(corrected)
    .sort(([, one], [, two]) => two - one)
    .map(([detail, count]) =>
      detail === 'amounts'
        ? `amounts on ${count} ${count === 1 ? 'bill' : 'bills'}`
        : `${count} ${detail}${count === 1 ? '' : 's'}`,
    )
    .join(', ');
}

function scoreText(record: ReadingRecord): string {
  const {bills_compared: compared, compared_right: right} = record;
  if (compared === 0) {
    return (
      'No score yet. At most once a week, Lemon asks in To-Do if one bill it booked by itself ' +
      'is right. Your answers make the score.'
    );
  }
  return compared === 1
    ? `You compared 1 bill that Lemon booked by itself. It was ${right === 1 ? 'right' : 'wrong'}.`
    : `You compared ${compared} bills that Lemon booked by itself. ${right} of them were right.`;
}

/** How far Lemon's reading can be trusted, next to the choice how much it does by itself. */
export function ReadingRecordSection({profile}: {profile: BrandProfile}) {
  const [record, setRecord] = useState<ReadingRecord | null>(null);

  useEffect(() => {
    let cancelled = false;
    void getReadingRecord().then((res) => {
      if (!cancelled) {
        setRecord(res.ok ? res.data : null);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [profile.brand_id]);

  if (record === null || record.bills_read === 0) {
    return null;
  }
  return (
    <VStack gap={1}>
      <Heading level={4}>How often Lemon reads a bill right</Heading>
      <Text>{scoreText(record)}</Text>
      <Text color="secondary">
        {record.bills_corrected === 0
          ? `Lemon read ${record.bills_read} of your saved bills, and you corrected none.`
          : `Lemon read ${record.bills_read} of your saved bills, and you corrected ` +
            `${record.bills_corrected}: ${correctedText(record.corrected)}.`}
      </Text>
    </VStack>
  );
}
