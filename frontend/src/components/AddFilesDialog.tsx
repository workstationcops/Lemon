import {useRef, useState, type ChangeEvent} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Icon} from '@astryxdesign/core/Icon';
import {List, ListItem} from '@astryxdesign/core/List';
import {ProgressBar} from '@astryxdesign/core/ProgressBar';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {countFiles, type FileGroup, type SortedBatch, type SortedFile} from '../lib/addFiles';
import {undoBill} from '../lib/api';
import {AppDialog} from './AppDialog';

interface AddFilesDialogProps {
  isOpen: boolean;
  isRunning: boolean;
  /** The files being sorted or sorted last. Null shows the place to drop files. */
  batch: SortedBatch | null;
  onAddFiles: (files: File[]) => void;
  onMutated: () => Promise<void>;
  onOpenTodo: () => void;
  onOpenProducts: () => void;
  onTypeBill: () => void;
  onMatchSales: () => void;
  onClose: () => void;
}

const GROUPS: {group: FileGroup; title: string}[] = [
  {group: 'check', title: 'Needs a check'},
  {group: 'added', title: 'Added'},
  {group: 'skipped', title: 'Skipped'},
];

/** The one place to add files: drop them, see how far Lemon is, then what became of each file. */
export function AddFilesDialog({
  isOpen,
  isRunning,
  batch,
  onAddFiles,
  onMutated,
  onOpenTodo,
  onOpenProducts,
  onTypeBill,
  onMatchSales,
  onClose,
}: AddFilesDialogProps) {
  const filesRef = useRef<HTMLInputElement | null>(null);
  const folderRef = useRef<HTMLInputElement | null>(null);
  const [undoingId, setUndoingId] = useState('');
  const [undone, setUndone] = useState<Record<string, string>>({});
  const isDone = batch !== null && !isRunning;

  function handlePicked(e: ChangeEvent<HTMLInputElement>) {
    const list = e.target.files ? Array.from(e.target.files) : [];
    e.target.value = '';
    if (list.length > 0) {
      onAddFiles(list);
    }
  }

  async function handleUndo(file: SortedFile) {
    setUndoingId(file.bill_id);
    const res = await undoBill(file.bill_id);
    setUndoingId('');
    setUndone((prev) => ({
      ...prev,
      [file.bill_id]: res.ok
        ? 'Taken out of your books. It waits in To-Do.'
        : res.error || 'Lemon could not undo this. Try again.',
    }));
    if (res.ok) {
      await onMutated();
    }
  }

  function renderFile(file: SortedFile) {
    const isOneBill = file.group === 'added' && Boolean(file.bill_id);
    return (
      <ListItem
        key={file.id}
        label={<Text weight="medium">{file.filename}</Text>}
        description={
          <Text type="supporting" color="secondary">
            {undone[file.bill_id] ??
              [file.sheet_note, file.summary].filter(Boolean).join(' · ')}
          </Text>
        }
        endContent={
          isOneBill && !undone[file.bill_id] ? (
            <Button
              label="Undo"
              variant="ghost"
              size="sm"
              isLoading={undoingId === file.bill_id}
              isDisabled={undoingId !== ''}
              onClick={() => void handleUndo(file)}
            />
          ) : file.label === 'Shopify products' && file.group === 'check' ? (
            <Button
              label="Look"
              variant="ghost"
              size="sm"
              onClick={() => {
                onClose();
                onOpenProducts();
              }}
            />
          ) : undefined
        }
      />
    );
  }

  const todoCount = batch?.todo_count ?? 0;
  let title = 'Add files';
  if (isRunning) {
    title = 'Sorting your files…';
  } else if (isDone) {
    title = batch.error ? 'Not added' : `${countFiles(batch.total)} sorted`;
  }

  return (
    <AppDialog
      title={title}
      isOpen={isOpen}
      onClose={onClose}
      width={620}
      footer={
        batch === null ? undefined : (
          <HStack hAlign="between" vAlign="center" gap={2} wrap="wrap">
            {isDone ? (
              <HStack gap={2}>
                <Button label="Add more files" variant="ghost" onClick={() => filesRef.current?.click()} />
                <Button label="Add a folder" variant="ghost" onClick={() => folderRef.current?.click()} />
              </HStack>
            ) : (
              <Text type="supporting" color="secondary">
                You can close this. Lemon carries on.
              </Text>
            )}
            <HStack gap={2}>
              <Button
                label={isDone ? 'Done' : 'Close'}
                variant={isDone && todoCount === 0 ? 'primary' : 'secondary'}
                onClick={onClose}
              />
              {isDone && todoCount > 0 && (
                <Button
                  label="Open To-Do"
                  variant="primary"
                  onClick={() => {
                    onClose();
                    onOpenTodo();
                  }}
                />
              )}
            </HStack>
          </HStack>
        )
      }>
      {batch === null && (
        <>
          <Card padding={6}>
            <EmptyState
              icon={<Icon icon="upload" size="lg" />}
              title="Drop your files or a whole folder here"
              description="Bills, photos, sales reports, payouts, bank statements and GST files, all mixed. Lemon looks inside each one and puts it in the right place."
              actions={
                <HStack gap={2} wrap="wrap" hAlign="center">
                  <Button
                    label="Choose files"
                    variant="primary"
                    onClick={() => filesRef.current?.click()}
                  />
                  <Button
                    label="Choose a folder"
                    variant="secondary"
                    onClick={() => folderRef.current?.click()}
                  />
                </HStack>
              }
            />
          </Card>
          <Collapsible
            defaultIsOpen={false}
            trigger={
              <Text type="supporting" color="secondary" weight="medium">
                Advanced / Manual
              </Text>
            }>
            <HStack gap={2} wrap="wrap" paddingBlockStart={2}>
              <Button label="Type a bill" variant="secondary" size="sm" onClick={onTypeBill} />
              <Button
                label="Match sales files by hand"
                variant="secondary"
                size="sm"
                onClick={onMatchSales}
              />
            </HStack>
          </Collapsible>
        </>
      )}

      {batch !== null && isRunning && (
        <ProgressBar
          label="Files sorted"
          value={batch.done}
          max={Math.max(1, batch.total)}
          hasValueLabel
          formatValueLabel={() => `${batch.done} of ${batch.total}`}
        />
      )}

      {isDone && batch.error && (
        <Banner status="error" collapsible={false} title={batch.error} />
      )}

      {isDone &&
        GROUPS.map(({group, title: groupTitle}) => {
          // Bills first: one that was stopped is what matters most.
          const files = batch.files
            .filter((file) => file.group === group)
            .sort((a, b) => Number(Boolean(b.bill_id)) - Number(Boolean(a.bill_id)));
          if (files.length === 0) {
            return null;
          }
          return (
            <Collapsible
              key={`${batch.batch_id}-${group}`}
              defaultIsOpen={group !== 'skipped' || files.length === batch.files.length}
              trigger={<Text weight="semibold">{`${groupTitle} (${files.length})`}</Text>}>
              <List density="compact" hasDividers>
                {files.map(renderFile)}
              </List>
            </Collapsible>
          );
        })}

      <VStack gap={0}>
        <input ref={filesRef} type="file" multiple hidden onChange={handlePicked} />
        <input
          ref={(el) => {
            folderRef.current = el;
            el?.setAttribute('webkitdirectory', '');
          }}
          type="file"
          multiple
          hidden
          onChange={handlePicked}
        />
      </VStack>
    </AppDialog>
  );
}
