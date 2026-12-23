import {useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Button} from '@astryxdesign/core/Button';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {apiPost} from '../../lib/api';
import {LEMON_CLOSED_EVENT} from '../../lib/constants';

export function QuitLemonSection() {
  const showToast = useToast();
  const [isAsking, setIsAsking] = useState(false);
  const [isClosing, setIsClosing] = useState(false);

  async function quitLemon() {
    setIsClosing(true);
    const res = await apiPost<{error?: string}>('/api/v1/app/quit');
    setIsClosing(false);
    setIsAsking(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not close Lemon. Please try again.',
        type: 'error',
        uniqueID: 'quit-err',
      });
      return;
    }
    window.dispatchEvent(new Event(LEMON_CLOSED_EVENT));
  }

  return (
    <VStack gap={3}>
      <Heading level={4}>Quit Lemon</Heading>
      <Text color="secondary">
        Closing this browser tab leaves Lemon running in the background. Quit when you are done for
        the day or before you shut down.
      </Text>
      <HStack>
        <Button label="Quit Lemon" variant="secondary" onClick={() => setIsAsking(true)} />
      </HStack>
      <AlertDialog
        isOpen={isAsking}
        onOpenChange={(open) => {
          if (!open && !isClosing) {
            setIsAsking(false);
          }
        }}
        title="Quit Lemon?"
        description="Your books are saved. To use Lemon again, open it from the Start menu or your desktop."
        actionLabel="Quit"
        cancelLabel="Keep it open"
        actionVariant="primary"
        isActionLoading={isClosing}
        onAction={() => void quitLemon()}
      />
    </VStack>
  );
}
