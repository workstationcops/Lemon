import type {ReactNode} from 'react';
import {AppShell} from '@astryxdesign/core/AppShell';
import {Badge} from '@astryxdesign/core/Badge';
import {Divider} from '@astryxdesign/core/Divider';
import {Layout, LayoutContent, LayoutPanel} from '@astryxdesign/core/Layout';
import {ResizeHandle, useResizable} from '@astryxdesign/core/Resizable';
import {
  SideNav,
  SideNavHeading,
  SideNavItem,
  SideNavSection,
} from '@astryxdesign/core/SideNav';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {
  BanknotesIcon,
  BuildingStorefrontIcon,
  ChatBubbleLeftRightIcon,
  CheckCircleIcon,
  Cog6ToothIcon,
  HomeIcon,
} from '@heroicons/react/24/outline';
import {
  BanknotesIcon as BanknotesSolidIcon,
  ChatBubbleLeftRightIcon as ChatSolidIcon,
  CheckCircleIcon as CheckSolidIcon,
  Cog6ToothIcon as CogSolidIcon,
  HomeIcon as HomeSolidIcon,
} from '@heroicons/react/24/solid';
import {LemonMark} from '../components/LemonMark';
import type {BrandProfile, NavDestination} from '../lib/types';

interface LemonShellProps {
  activeNav: NavDestination;
  pendingCount: number;
  profile: BrandProfile;
  activeReturnPeriod: string;
  periodOptions: Array<{value: string; label: string; description: string}>;
  companiesCount: number;
  activeGstinsCount: number;
  banner?: ReactNode;
  /** Ask Lemon at the side of the page; null when it is closed. */
  chatPanel: ReactNode;
  onSelectNav: (dest: NavDestination) => void;
  onToggleChat: () => void;
  onChangeReturnPeriod: (period: string) => void;
  onOpenCompanySwitcher: () => void;
  children: ReactNode;
}

export function LemonShell({
  activeNav,
  pendingCount,
  profile,
  activeReturnPeriod,
  periodOptions,
  companiesCount,
  activeGstinsCount,
  banner,
  chatPanel,
  onSelectNav,
  onToggleChat,
  onChangeReturnPeriod,
  onOpenCompanySwitcher,
  children,
}: LemonShellProps) {
  const chatWidth = useResizable({
    defaultSize: 400,
    minSize: 340,
    maxSize: 640,
    autoSaveId: 'lemon-chat-panel',
  });

  return (
    <AppShell
      contentPadding={0}
      variant="elevated"
      banner={banner}
      mobileNav={{hasToggle: true}}
      sideNav={
        <SideNav
          collapsible
          resizable={{defaultWidth: 256, minWidth: 220, maxWidth: 320}}
          header={
            <SideNavHeading
              heading="Lemon"
              subheading="Calm D2C Books & Tax"
              icon={<LemonMark size={32} />}
              headingHref="#home"
            />
          }
          footer={
            <SideNavSection title="Your Brand" isHeaderHidden>
              <SideNavItem
                label={profile.brand_name || 'Set up brand'}
                icon={BuildingStorefrontIcon}
                endContent={
                  <HStack gap={1.5} vAlign="center">
                    {(companiesCount > 1 || activeGstinsCount > 1) && (
                      <Badge
                        label={
                          companiesCount > 1
                            ? `${companiesCount} companies`
                            : `${activeGstinsCount} GSTINs`
                        }
                        variant="neutral"
                      />
                    )}
                    <StatusDot
                      variant={profile.brand_gstin ? 'success' : 'neutral'}
                      label={profile.brand_state}
                    />
                  </HStack>
                }
                onClick={(e) => {
                  e.preventDefault();
                  onOpenCompanySwitcher();
                }}
              />
            </SideNavSection>
          }>
          <SideNavSection title="Workspace" isHeaderHidden>
            <SideNavItem
              label="Home"
              icon={HomeIcon}
              selectedIcon={HomeSolidIcon}
              isSelected={activeNav === 'home'}
              onClick={(e) => {
                e.preventDefault();
                onSelectNav('home');
              }}
            />
            <SideNavItem
              label="To-Do"
              icon={CheckCircleIcon}
              selectedIcon={CheckSolidIcon}
              isSelected={activeNav === 'todo'}
              endContent={
                pendingCount > 0 ? (
                  <Badge
                    label={String(pendingCount)}
                    variant={pendingCount > 0 ? 'warning' : 'neutral'}
                  />
                ) : undefined
              }
              onClick={(e) => {
                e.preventDefault();
                onSelectNav('todo');
              }}
            />
            <SideNavItem
              label="Money & Tax"
              icon={BanknotesIcon}
              selectedIcon={BanknotesSolidIcon}
              isSelected={activeNav === 'money'}
              onClick={(e) => {
                e.preventDefault();
                onSelectNav('money');
              }}
            />
          </SideNavSection>
          <SideNavSection title="Filing Month" isHeaderHidden>
            <VStack paddingInline={2} paddingBlock={1}>
              <Selector
                label="Month"
                size="sm"
                variant="ghost"
                options={periodOptions}
                value={activeReturnPeriod}
                onChange={(value) => value && onChangeReturnPeriod(value)}
              />
            </VStack>
          </SideNavSection>
          <Divider />
          <SideNavSection title="Help and settings" isHeaderHidden>
            <SideNavItem
              label="Ask Lemon"
              icon={ChatBubbleLeftRightIcon}
              selectedIcon={ChatSolidIcon}
              isSelected={activeNav === 'ask'}
              onClick={(e) => {
                e.preventDefault();
                onToggleChat();
              }}
            />
            <SideNavItem
              label="Setup"
              icon={Cog6ToothIcon}
              selectedIcon={CogSolidIcon}
              isSelected={activeNav === 'setup'}
              onClick={(e) => {
                e.preventDefault();
                onSelectNav('setup');
              }}
            />
          </SideNavSection>
        </SideNav>
      }>
      <Layout
        height="fill"
        padding={0}
        content={
          <LayoutContent padding={0} isScrollable={false}>
            {children}
          </LayoutContent>
        }
        end={
          chatPanel ? (
            <>
              <ResizeHandle
                direction="horizontal"
                isReversed
                hasDivider
                resizable={chatWidth}
                label="Resize Ask Lemon"
              />
              <LayoutPanel
                resizable={chatWidth}
                padding={0}
                isScrollable={false}
                role="complementary"
                label="Ask Lemon">
                {chatPanel}
              </LayoutPanel>
            </>
          ) : undefined
        }
      />
    </AppShell>
  );
}
