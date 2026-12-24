import {useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {
  ChatComposer,
  ChatComposerInput,
  type ChatComposerInputHandle,
} from '@astryxdesign/core/Chat';
import {ClickableCard} from '@astryxdesign/core/ClickableCard';
import {Grid} from '@astryxdesign/core/Grid';
import {Icon} from '@astryxdesign/core/Icon';
import {Layout, LayoutContent, VStack, HStack} from '@astryxdesign/core/Layout';
import {Heading, Text} from '@astryxdesign/core/Text';
import {SparklesIcon} from '@heroicons/react/24/outline';
import {BROWSER_PLACEHOLDER, BrowserToggle} from '../components/BrowserToggle';
import {ACCEPTED_UPLOAD_EXTENSIONS} from '../lib/folderIntake';

interface AskLemonLandingProps {
  brandName: string;
  pendingCount: number;
  isBusy: boolean;
  onAsk: (question: string, isForBrowser?: boolean) => void;
  onDropFiles: (files: File[]) => void;
  onOpenTodo: () => void;
  onOpenFiling: () => void;
}

const STARTER_TILES = [
  {
    id: 'upload',
    heading: 'Add a bill or statement',
    body: 'Drop a receipt photo, PDF, or bank sheet',
  },
  {
    id: 'price',
    heading: 'Check a product price or discount',
    body: 'Avoid hidden GST jumps on discounted items',
  },
  {
    id: 'filing',
    heading: 'Close this month & file GST',
    body: 'Review sales, credits, and prepare returns',
  },
  {
    id: 'ca',
    heading: 'Send clean files to my CA',
    body: 'Download Tally, Zoho, or yearly pack in 1 click',
  },
] as const;

export function AskLemonLanding({
  brandName,
  pendingCount,
  isBusy,
  onAsk,
  onDropFiles,
  onOpenTodo,
  onOpenFiling,
}: AskLemonLandingProps) {
  const inputRef = useRef<ChatComposerInputHandle>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const folderRef = useRef<HTMLInputElement | null>(null);
  const [isForBrowser, setIsForBrowser] = useState(false);
  const placeholder = isForBrowser
    ? BROWSER_PLACEHOLDER
    : 'Ask anything about your bills, GST, pricing, or drop a file…';

  function handleTileClick(id: (typeof STARTER_TILES)[number]['id']) {
    if (id === 'upload') {
      fileRef.current?.click();
      return;
    }
    if (id === 'price') {
      onAsk('Will 15% off on a ₹2,999 jacket cause a GST trap?');
      return;
    }
    if (id === 'filing') {
      onOpenFiling();
      return;
    }
    onAsk('Send clean files to my CA');
  }

  return (
    <Layout
      height="fill"
      contentWidth={720}
      padding={6}
      content={
        <LayoutContent role="main">
          <VStack gap={8} vAlign="center" minHeight="100%">
            <VStack gap={2}>
              <HStack gap={2} vAlign="center">
                <Icon icon={SparklesIcon} size="md" color="accent" />
                <Text type="large" color="secondary">
                  {brandName}
                </Text>
              </HStack>
              <Heading level={1} type="display-2">
                What can I help with today?
              </Heading>
              {pendingCount > 0 && (
                <HStack>
                  <Button
                    label={`${pendingCount} quick thing${pendingCount === 1 ? '' : 's'} waiting in To-Do →`}
                    variant="ghost"
                    size="sm"
                    onClick={onOpenTodo}
                  />
                </HStack>
              )}
            </VStack>

            <ChatComposer
              isDisabled={isBusy}
              placeholder={placeholder}
              onSubmit={(val) => {
                const text = val.trim();
                if (text) {
                  onAsk(text, isForBrowser);
                  setIsForBrowser(false);
                }
              }}
              input={
                <ChatComposerInput
                  handleRef={inputRef}
                  placeholder={placeholder}
                  onFiles={(files) => {
                    if (files.length > 0) {
                      onDropFiles(files);
                    }
                  }}
                />
              }
              footerActions={
                <HStack gap={1}>
                  <Button
                    label="Add files"
                    variant="ghost"
                    size="sm"
                    icon={<Icon icon="upload" size="sm" />}
                    onClick={() => fileRef.current?.click()}
                  />
                  <Button
                    label="Upload folder"
                    variant="ghost"
                    size="sm"
                    onClick={() => folderRef.current?.click()}
                  />
                  <BrowserToggle isOn={isForBrowser} onChange={setIsForBrowser} />
                </HStack>
              }
            />

            <input
              ref={fileRef}
              type="file"
              multiple
              accept={ACCEPTED_UPLOAD_EXTENSIONS}
              hidden
              onChange={(e) => {
                const list = e.target.files ? Array.from(e.target.files) : [];
                if (list.length > 0) {
                  onDropFiles(list);
                }
                e.target.value = '';
              }}
            />
            <input
              ref={(el) => {
                folderRef.current = el;
                if (el) {
                  el.setAttribute('webkitdirectory', '');
                  el.setAttribute('directory', '');
                }
              }}
              type="file"
              multiple
              hidden
              onChange={(e) => {
                const list = e.target.files ? Array.from(e.target.files) : [];
                if (list.length > 0) {
                  onDropFiles(list);
                }
                e.target.value = '';
              }}
            />

            <Grid columns={{minWidth: 260}} gap={3}>
              {STARTER_TILES.map((tile) => (
                <ClickableCard
                  key={tile.id}
                  label={tile.heading}
                  variant="muted"
                  padding={4}
                  onClick={() => handleTileClick(tile.id)}>
                  <VStack gap={1}>
                    <Heading level={4}>{tile.heading}</Heading>
                    <Text type="supporting" color="secondary">
                      {tile.body}
                    </Text>
                  </VStack>
                </ClickableCard>
              ))}
            </Grid>
          </VStack>
        </LayoutContent>
      }
    />
  );
}
