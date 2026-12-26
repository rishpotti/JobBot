import { Component, type ErrorInfo, type ReactNode } from 'react';
import { ErrorState } from '../ui';

export class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state = { error: null as Error | null };
  static getDerivedStateFromError(error: Error) { return { error }; }
  componentDidCatch(error: Error, info: ErrorInfo) { console.error(error, info.componentStack); }
  render() {
    return this.state.error
      ? <ErrorState message={this.state.error.message} onRetry={() => this.setState({ error: null })} />
      : this.props.children;
  }
}
