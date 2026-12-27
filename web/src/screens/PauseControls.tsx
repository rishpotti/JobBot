import { useAgent } from '../data/queries';
import { Button } from '../ui';
import { useQueue } from './queue';

/** Pause or resume the laptop's scheduled runs. The buttons queue a command the agent applies (so they work from the phone). */
export function PauseControls() {
  const agent = useAgent().data;
  const { queue, pending } = useQueue();
  const until = agent?.paused_until ? new Date(agent.paused_until).toISOString().slice(0, 16).replace('T', ' ') + ' UTC' : '';
  return (
    <div className="flex flex-col gap-2">
      <p>
        {agent?.paused ? `Scheduled runs are paused${until ? ` until ${until}` : ''}.` : 'Scheduled runs are on.'}
        {agent && !agent.online && ' The laptop is offline, so a change applies when it wakes.'}
      </p>
      <div role="group" aria-label="Pause controls" className="flex flex-wrap gap-2">
        <Button disabled={pending} onClick={() => void queue('pause', { hours: 1 }, 'pause for 1 hour')}>Pause 1h</Button>
        <Button disabled={pending} onClick={() => void queue('pause', { hours: 8 }, 'pause for 8 hours')}>Pause 8h</Button>
        <Button disabled={pending} variant="primary" onClick={() => void queue('resume', {}, 'resume')}>Resume</Button>
      </div>
    </div>
  );
}
