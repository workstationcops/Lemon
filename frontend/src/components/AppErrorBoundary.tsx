import {Component, type ErrorInfo, type ReactNode} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Center} from '@astryxdesign/core/Center';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Icon} from '@astryxdesign/core/Icon';
import {HStack} from '@astryxdesign/core/Stack';
import {ExclamationTriangleIcon} from '@heroicons/react/24/outline';

interface AppErrorBoundaryProps {
  children: ReactNode;
}

interface AppErrorBoundaryState {
  hasError: boolean;
}

export class AppErrorBoundary extends Component<AppErrorBoundaryProps, AppErrorBoundaryState> {
  state: AppErrorBoundaryState = {hasError: false};

  static getDerivedStateFromError(): AppErrorBoundaryState {
    return {hasError: true};
  }

  componentDidCatch(error: Error, errorInfo: ErrorInfo): void {
    console.error('Lemon UI error boundary caught an error.', error, errorInfo);
  }

  render(): ReactNode {
    if (this.state.hasError) {
      return (
        <Center height="100dvh">
          <EmptyState
            icon={<Icon icon={ExclamationTriangleIcon} size="lg" />}
            title="Something unexpected happened"
            description="Your books are safely stored locally. Try again or reload Lemon."
            actions={
              <HStack gap={2}>
                <Button
                  label="Try again"
                  variant="primary"
                  onClick={() => this.setState({hasError: false})}
                />
                <Button
                  label="Reload Lemon"
                  variant="secondary"
                  onClick={() => window.location.reload()}
                />
              </HStack>
            }
          />
        </Center>
      );
    }
    return this.props.children;
  }
}
