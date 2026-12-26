import {useEffect, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {apiDelete, apiGet, apiPost, type ApiResult} from '../../lib/api';
import type {BrowserWebsites} from '../../lib/types';

const NOTHING: BrowserWebsites = {always_allowed: [], has_sign_ins: false};

/** What the founder let Lemon's browser keep. Hidden until there is something to take back. */
export function WebsitesSection() {
  const [websites, setWebsites] = useState<BrowserWebsites>(NOTHING);
  const [problem, setProblem] = useState('');
  const [isBusy, setIsBusy] = useState(false);

  function take(res: ApiResult<BrowserWebsites>) {
    if (res.ok) {
      setWebsites(res.data);
      setProblem('');
    } else {
      setProblem(res.error || 'That did not work. Please try again.');
    }
  }

  useEffect(() => {
    void apiGet<BrowserWebsites>('/api/v1/browser/websites').then((res) => {
      if (res.ok) {
        setWebsites(res.data);
      }
    });
  }, []);

  async function change(request: Promise<ApiResult<BrowserWebsites>>) {
    setIsBusy(true);
    take(await request);
    setIsBusy(false);
  }

  if (!websites.has_sign_ins && websites.always_allowed.length === 0 && !problem) {
    return null;
  }

  return (
    <Card padding={4} variant="muted">
      <VStack gap={4}>
        <VStack gap={1}>
          <Heading level={3}>Websites Lemon uses</Heading>
          <Text type="supporting" color="secondary">
            Lemon has its own browser window for websites, apart from yours. It stays signed in where
            you signed in.
          </Text>
        </VStack>
        {websites.always_allowed.map((name) => (
          <HStack key={name} hAlign="between" vAlign="center" gap={2}>
            <Text>{name} is always allowed</Text>
            <Button
              label="Ask me again"
              variant="secondary"
              size="sm"
              isDisabled={isBusy}
              onClick={() =>
                void change(
                  apiDelete<BrowserWebsites>(
                    `/api/v1/browser/websites/${encodeURIComponent(name)}`,
                  ),
                )
              }
            />
          </HStack>
        ))}
        <HStack>
          <Button
            label="Sign out of all websites"
            variant="secondary"
            size="sm"
            isDisabled={isBusy}
            onClick={() =>
              void change(apiPost<BrowserWebsites>('/api/v1/browser/websites/forget', {}))
            }
          />
        </HStack>
        {problem && (
          <Text type="supporting" color="secondary">
            {problem}
          </Text>
        )}
      </VStack>
    </Card>
  );
}
