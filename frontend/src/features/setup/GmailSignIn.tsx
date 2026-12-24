import {useCallback, useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Spinner} from '@astryxdesign/core/Spinner';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {apiPost} from '../../lib/api';
import type {GmailSignInState} from '../../lib/types';

const ASK_EVERY_MS = 2500;

interface GmailSignInProps {
  /** True when at least one inbox is connected, so the button adds one more. */
  hasInbox: boolean;
  isDisabled?: boolean;
  onConnected: (emailAddress: string) => void | Promise<void>;
}

/**
 * Shows the page in a tab that is still empty. The Composio approval is followed by Google in the
 * same tab, and a browser lets Lemon move a tab only while the two stay linked. Any other page
 * gets a tab that cannot reach back into Lemon.
 */
function showFirst(tab: Window, next: GmailSignInState) {
  if (next.step !== 'approve') {
    tab.opener = null;
  }
  tab.location.href = next.url;
}

/** One button. It opens the sign-in in a new tab and waits here until the inbox is connected. */
export function GmailSignIn({hasInbox, isDisabled = false, onConnected}: GmailSignInProps) {
  const [state, setState] = useState<GmailSignInState | null>(null);
  const [isStarting, setIsStarting] = useState(false);
  const [problem, setProblem] = useState('');
  // True when the browser did not open the page by itself, so the button has to.
  const [isPageClosed, setIsPageClosed] = useState(false);
  const tabRef = useRef<Window | null>(null);
  const urlRef = useRef('');
  const isAskingRef = useRef(false);
  const onConnectedRef = useRef(onConnected);
  onConnectedRef.current = onConnected;

  /** Shows a page in the sign-in tab. False when the browser no longer lets Lemon do that. */
  function showInTab(url: string): boolean {
    const tab = tabRef.current;
    if (!tab || tab.closed) {
      return false;
    }
    try {
      tab.location.href = url;
      return true;
    } catch {
      return false;
    }
  }

  const take = useCallback((next: GmailSignInState) => {
    if (next.step === 'done' || next.step === 'stopped') {
      setState(null);
      urlRef.current = '';
      tabRef.current = null;
      if (next.step === 'done') {
        void onConnectedRef.current(next.email_address);
      } else {
        setProblem(next.plain_english_message);
      }
      return;
    }
    if (next.url !== urlRef.current) {
      const isFirst = !urlRef.current;
      urlRef.current = next.url;
      if (isFirst && tabRef.current && !tabRef.current.closed) {
        showFirst(tabRef.current, next);
        setIsPageClosed(false);
      } else {
        setIsPageClosed(!showInTab(next.url));
      }
    }
    setState(next);
  }, []);

  const signInId = state?.signin_id ?? '';
  useEffect(() => {
    if (!signInId) {
      return;
    }
    let isOver = false;
    const ask = async () => {
      if (isAskingRef.current) {
        return;
      }
      isAskingRef.current = true;
      const res = await apiPost<GmailSignInState>('/api/v1/gmail/signin/check', {
        signin_id: signInId,
      });
      isAskingRef.current = false;
      // A missed answer is not the end: the next one comes in a moment.
      if (!isOver && res.data.step) {
        take(res.data);
      }
    };
    const timer = window.setInterval(() => void ask(), ASK_EVERY_MS);
    const onFocus = () => void ask();
    window.addEventListener('focus', onFocus);
    return () => {
      isOver = true;
      window.clearInterval(timer);
      window.removeEventListener('focus', onFocus);
    };
  }, [signInId, take]);

  async function start() {
    setProblem('');
    setIsStarting(true);
    // Opened during the click, because a browser blocks a tab that opens later.
    const tab = window.open('', '_blank');
    tabRef.current = tab;
    urlRef.current = '';
    const res = await apiPost<GmailSignInState>('/api/v1/gmail/signin');
    setIsStarting(false);
    if (res.data.step === 'approve' || res.data.step === 'google') {
      take(res.data);
      return;
    }
    tab?.close();
    tabRef.current = null;
    setProblem(
      res.data.plain_english_message || res.error || 'Could not open the sign-in. Try again.',
    );
  }

  function openAgain() {
    const tab = window.open('', '_blank');
    tabRef.current = tab;
    if (state && tab) {
      showFirst(tab, state);
    }
    setIsPageClosed(!tab);
  }

  function cancel() {
    void apiPost('/api/v1/gmail/signin/cancel', {signin_id: signInId});
    setState(null);
    urlRef.current = '';
    tabRef.current = null;
  }

  if (state) {
    const isApproving = state.step === 'approve';
    return (
      <VStack gap={2}>
        <HStack gap={2} vAlign="center">
          <Spinner size="sm" />
          <Text weight="semibold">
            {isApproving ? 'Approve Lemon in the other tab' : 'Choose your Gmail account'}
          </Text>
        </HStack>
        <Text type="supporting" color="secondary">
          {isApproving
            ? `You do this only once. Sign in to Composio, or make a free account, and check that the page shows ${state.code}. Google opens next.`
            : `${isPageClosed ? 'Press Open Google. It' : 'Google'} asks which account to use. Allow access, and the inbox shows up here.`}
        </Text>
        <HStack gap={2} wrap="wrap">
          <Button
            label={isApproving ? 'Open the page' : 'Open Google'}
            variant={isPageClosed ? 'primary' : 'secondary'}
            size="sm"
            onClick={openAgain}
          />
          <Button label="Cancel" variant="ghost" size="sm" onClick={cancel} />
        </HStack>
      </VStack>
    );
  }

  return (
    <VStack gap={2}>
      <HStack>
        <Button
          label={hasInbox ? 'Add another Gmail' : 'Connect Gmail'}
          variant={hasInbox ? 'secondary' : 'primary'}
          size="sm"
          isLoading={isStarting}
          isDisabled={isDisabled}
          onClick={() => void start()}
        />
      </HStack>
      {problem && (
        <Text type="supporting" color="secondary">
          {problem}
        </Text>
      )}
    </VStack>
  );
}
