import {useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {StatusText} from '../../components/StatusText';
import {deleteDatalabKey, saveDatalabKey} from '../../lib/api';

interface ScanReaderKeyProps {
  isSaved: boolean;
  isActive: boolean;
  keyPreview?: string;
  onChanged: () => Promise<void>;
}

/** The Datalab bill reader key, active on startup whenever saved. */
export function ScanReaderKey({
  isSaved,
  isActive,
  keyPreview = '',
  onChanged,
}: ScanReaderKeyProps) {
  const showToast = useToast();
  const [keyDraft, setKeyDraft] = useState('');
  const [keyError, setKeyError] = useState('');
  const [isBusy, setIsBusy] = useState(false);

  async function handleSave() {
    setIsBusy(true);
    const res = await saveDatalabKey(keyDraft.trim());
    setIsBusy(false);
    if (!res.ok || !res.data.ok) {
      setKeyError(res.ok ? res.data.message : res.error || 'Lemon could not save the Datalab key.');
      return;
    }
    setKeyDraft('');
    showToast({body: res.data.message, type: 'info', uniqueID: 'datalab-key'});
    await onChanged();
  }

  async function handleRemove() {
    setIsBusy(true);
    const res = await deleteDatalabKey();
    setIsBusy(false);
    showToast({
      body: res.ok ? 'Datalab key removed.' : res.error || 'Lemon could not remove the Datalab key.',
      type: res.ok ? 'info' : 'error',
      uniqueID: 'datalab-key',
    });
    if (res.ok) {
      setKeyError('');
      await onChanged();
    }
  }

  return (
    <VStack gap={2}>
      <Heading level={4}>Datalab bill reader</Heading>
      <Text type="supporting" color="secondary">
        Reads photos, scans, and tricky PDF bills automatically every time Lemon starts. Costs less
        than ₹1 a page, inside your monthly budget below.
      </Text>
      {isSaved && (
        <HStack gap={2} vAlign="center" wrap="wrap">
          <StatusText
            variant={isActive ? 'success' : 'neutral'}
            label={isActive ? 'Active on startup' : 'Key saved (paused while AI is off)'}
          />
          {keyPreview && (
            <Text type="supporting" color="secondary">
              Saved key: {keyPreview} (never shown in full again)
            </Text>
          )}
        </HStack>
      )}
      <HStack gap={2} vAlign="end" wrap="wrap">
        <TextInput
          type="password"
          autoComplete="off"
          label={isSaved ? 'Replace Datalab key' : 'Datalab API key'}
          placeholder="Paste your Datalab key"
          value={keyDraft}
          onChange={value => {
            setKeyDraft(value);
            setKeyError('');
          }}
          status={keyError ? {type: 'error', message: keyError} : undefined}
          width={320}
        />
        <Button
          label="Save Datalab key"
          variant="secondary"
          size="sm"
          isLoading={isBusy}
          isDisabled={!keyDraft.trim()}
          onClick={() => void handleSave()}
        />
        {isSaved && (
          <Button
            label="Remove Datalab key"
            variant="destructive"
            size="sm"
            isLoading={isBusy}
            onClick={() => void handleRemove()}
          />
        )}
      </HStack>
    </VStack>
  );
}
