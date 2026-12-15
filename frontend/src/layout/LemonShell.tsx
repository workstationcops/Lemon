import type {ReactNode} from 'react';
import {AppShell} from '@astryxdesign/core/AppShell';
import {Badge} from '@astryxdesign/core/Badge';
import {Divider} from '@astryxdesign/core/Divider';
import {Icon} from '@astryxdesign/core/Icon';
import {NavIcon} from '@astryxdesign/core/NavIcon';
import {
  SideNav,
  SideNavHeading,
  SideNavItem,
  SideNavSection,
} from '@astryxdesign/core/SideNav';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {
  BanknotesIcon,
  BuildingStorefrontIcon,
  ChatBubbleLeftRightIcon,
  CheckCircleIcon,
  Cog6ToothIcon,
  SparklesIcon,
} from '@heroicons/react/24/outline';
import {
  BanknotesIcon as BanknotesSolidIcon,
  ChatBubbleLeftRightIcon as ChatSolidIcon,
  CheckCircleIcon as CheckSolidIcon,
  Cog6ToothIcon as CogSolidIcon,
} from '@heroicons/react/24/solid';
import type {BrandProfile, NavDestination} from '../lib/types';

interface LemonShellProps {
  activeNav: NavDestination;
  pendingCount: number;
  profile: BrandProfile;
  banner?: ReactNode;
  onSelectNav: (dest: NavDestination) => void;
  onOpenBrandSetup: () => void;
  children: ReactNode;
}

export function LemonShell({
  activeNav,
  pendingCount,
  profile,
  banner,
  onSelectNav,
  onOpenBrandSetup,
  children,
}: LemonShellProps) {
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
              icon={<NavIcon icon={<Icon icon={SparklesIcon} size="sm" />} />}
              headingHref="#ask"
            />
          }
          footer={
            <SideNavSection title="Your Brand" isHeaderHidden>
              <SideNavItem
                label={profile.brand_name || 'Set up brand'}
                icon={BuildingStorefrontIcon}
                endContent={
                  <StatusDot
                    variant={profile.brand_gstin ? 'success' : 'neutral'}
                    label={profile.brand_state}
                  />
                }
                onClick={(e) => {
                  e.preventDefault();
                  onOpenBrandSetup();
                }}
              />
            </SideNavSection>
          }>
          <SideNavSection title="Workspace" isHeaderHidden>
            <SideNavItem
              label="Ask Lemon"
              icon={ChatBubbleLeftRightIcon}
              selectedIcon={ChatSolidIcon}
              isSelected={activeNav === 'ask'}
              onClick={(e) => {
                e.preventDefault();
                onSelectNav('ask');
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
          <Divider />
          <SideNavSection title="Settings" isHeaderHidden>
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
      {children}
    </AppShell>
  );
}
