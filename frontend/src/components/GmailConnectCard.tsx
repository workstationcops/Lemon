import {useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import {GmailSignIn} from '../features/setup/GmailSignIn';
import type {GmailAccountInfo} from '../lib/types';

interface GmailConnectCardProps {
  accounts: GmailAccountInfo[];
  isBusy: boolean;
  onBringBills: () => void;
  onOpenSetup: () => void;
}

/** Connect one or more Gmail inboxes without leaving the chat. */
export function GmailConnectCard({
  accounts,
  isBusy,
  onBringBills,
  onOpenSetup,
}: GmailConnectCardProps) {
  const [added, setAdded] = useState<string[]>([]);
  const names = [
    ...new Set([...accounts.map((acc) => acc.email_address || acc.alias || 'Gmail inbox'), ...added]),
  ];
  const hasInbox = names.length > 0;

  return (
    <Card padding={4} variant="muted" width={560} maxWidth="100%">
      <VStack gap={3}>
        {names.map((name) => (
          <HStack key={name} gap={2} vAlign="center">
            <StatusDot variant="success" label="Connected" />
            <Text>{name}</Text>
          </HStack>
        ))}
        {hasInbox && (
          <HStack gap={2} wrap="wrap">
            <Button
              label="Bring in bills now"
              variant="primary"
              size="sm"
              isDisabled={isBusy}
              onClick={onBringBills}
            />
            <Button label="Manage in Setup" variant="ghost" size="sm" onClick={onOpenSetup} />
          </HStack>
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
