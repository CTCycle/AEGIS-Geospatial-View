import { RealtimeService } from './realtime.service';
import { RealtimeConnectionState } from './types';

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;
  readonly sent: string[] = [];
  readyState = FakeWebSocket.CONNECTING;
  onopen?: () => void;
  onmessage?: (event: MessageEvent<unknown>) => void;
  onerror?: () => void;
  onclose?: (event: CloseEvent) => void;
  closeCode?: number;
  closeReason?: string;

  constructor(readonly url: string, readonly protocol: string) {}

  send(value: string): void {
    this.sent.push(value);
  }

  close(code = 1000, reason = ''): void {
    // Browsers reject any client close code other than 1000 or 3000-4999.
    if (code !== 1000 && (code < 3000 || code > 4999)) {
      throw new DOMException(`invalid close code ${code}`, 'InvalidAccessError');
    }
    this.peerClose(code, reason);
  }

  peerClose(code: number, reason: string): void {
    this.closeCode = code;
    this.closeReason = reason;
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code, reason } as CloseEvent);
  }

  open(): void {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  receive(value: unknown): void {
    this.onmessage?.({ data: value } as MessageEvent<unknown>);
  }
}

describe('RealtimeService', () => {
  let service: RealtimeService;
  let sockets: FakeWebSocket[];
  let originalWebSocket: typeof WebSocket;
  let clockInstalled = false;

  beforeEach(() => {
    service = new RealtimeService();
    sockets = [];
    originalWebSocket = window.WebSocket;
    class RecordingWebSocket extends FakeWebSocket {
      static override readonly OPEN = FakeWebSocket.OPEN;
      static override readonly CLOSED = FakeWebSocket.CLOSED;

      constructor(url: string | URL, protocols?: string | string[]) {
        super(url.toString(), Array.isArray(protocols) ? protocols[0] ?? '' : protocols ?? '');
        sockets.push(this);
      }
    }
    (window as unknown as { WebSocket: typeof WebSocket }).WebSocket =
      RecordingWebSocket as unknown as typeof WebSocket;
  });

  afterEach(() => {
    service.disconnect({ discardPending: true });
    if (clockInstalled) {
      jasmine.clock().uninstall();
      clockInstalled = false;
    }
    window.WebSocket = originalWebSocket;
  });

  it('sends each pending command once per socket generation', () => {
    service.connect('conv-1');
    sockets[0].open();
    service.sendRunStart('hello', 'request-1');
    service.sendRunSteer('run-1', 'refine', 'steer-1');

    const commands = sockets[0].sent
      .map((value) => JSON.parse(value) as { type: string });
    expect(commands.filter((command) => command.type === 'run.start').length).toBe(1);
    expect(commands.filter((command) => command.type === 'run.steer').length).toBe(1);
  });

  it('reports page visibility changes to the server', () => {
    service.connect('conv-1');
    sockets[0].open();
    let visibility: DocumentVisibilityState = 'hidden';
    spyOnProperty(document, 'visibilityState', 'get').and.callFake(() => visibility);
    document.dispatchEvent(new Event('visibilitychange'));
    visibility = 'visible';
    document.dispatchEvent(new Event('visibilitychange'));

    const reports = sockets[0].sent
      .map((value) => JSON.parse(value) as { type: string; payload: { visibility?: string } })
      .filter((command) => command.type === 'client.visibility')
      .map((command) => command.payload.visibility);
    expect(reports).toEqual(['hidden', 'visible']);
  });

  it('replays an unacknowledged command after reconnect', () => {
    jasmine.clock().install();
    clockInstalled = true;
    spyOn(Math, 'random').and.returnValue(0);
    service.connect('conv-1');
    sockets[0].open();
    service.sendRunStart('hello', 'request-1');
    sockets[0].peerClose(1006, 'network');
    jasmine.clock().tick(500);
    expect(sockets.length).toBe(2);
    sockets[1].open();
    const resent = sockets[1].sent
      .map((value) => JSON.parse(value) as { type: string })
      .filter((command) => command.type === 'run.start');
    expect(resent.length).toBe(1);
    jasmine.clock().uninstall();
    clockInstalled = false;
  });

  it('does not carry pending commands across conversations', () => {
    service.connect('conv-1');
    sockets[0].open();
    service.sendRunStart('first conversation', 'request-1');

    service.connect('conv-2');
    expect(sockets[0].closeCode).toBe(1000);
    sockets[1].open();
    service.sendRunStart('second conversation', 'request-2');

    const secondConversationCommands = sockets[1].sent
      .map((value) => JSON.parse(value) as { type: string; payload: { message?: string } });
    expect(secondConversationCommands.filter(
      (command) => command.type === 'run.start' && command.payload.message === 'first conversation',
    ).length).toBe(0);
    expect(secondConversationCommands.filter(
      (command) => command.type === 'run.start' && command.payload.message === 'second conversation',
    ).length).toBe(1);
  });

  it('discards queued map acknowledgments before a newer run starts', () => {
    service.connect('conv-1');
    service.sendMapRenderAck({
      run_id: 'old-run',
      run_version: 1,
      map_session_id: 'old-map',
      collection_revision: 2,
      status: 'ready',
      viewport_bounds: [0, 0, 1, 1],
      checks: {},
      overlay_results: [],
    });

    service.discardPendingMapRenderAcks();
    service.sendRunStart('new request', 'request-2');
    sockets[0].open();

    const commands = sockets[0].sent.map((value) => JSON.parse(value) as {
      type: string;
      payload?: { run_id?: string; message?: string };
    });
    expect(commands.filter((command) => command.type === 'map.render_ack').length).toBe(0);
    expect(commands.filter((command) => command.type === 'map.render_ack' && command.payload?.run_id === 'old-run').length).toBe(0);
    expect(commands.filter((command) => command.type === 'run.start' && command.payload?.message === 'new request').length).toBe(1);
  });

  it('does not replay a command rejected by the server', () => {
    jasmine.clock().install();
    clockInstalled = true;
    spyOn(Math, 'random').and.returnValue(0);
    service.connect('conv-1');
    sockets[0].open();
    service.sendRunStart('hello', 'request-1');
    const start = JSON.parse(sockets[0].sent.at(-1) ?? '{}') as { message_id?: string };
    sockets[0].receive(JSON.stringify({
      protocol_version: 1,
      type: 'protocol.error',
      conversation_id: 'conv-1',
      correlation_id: start.message_id,
      payload: { code: 'run_conflict', fatal: false },
    }));
    sockets[0].peerClose(1006, 'network');
    jasmine.clock().tick(500);
    sockets[1].open();
    const resent = sockets[1].sent
      .map((value) => JSON.parse(value) as { type: string })
      .filter((command) => command.type === 'run.start');
    expect(resent.length).toBe(0);
    jasmine.clock().uninstall();
    clockInstalled = false;
  });

  it('reconnects and resends a command whose acknowledgement never arrives', () => {
    jasmine.clock().install();
    clockInstalled = true;
    spyOn(Math, 'random').and.returnValue(0);
    service.connect('conv-1');
    sockets[0].open();
    service.sendRunStart('hello', 'request-1');
    jasmine.clock().tick(10_000);
    expect(sockets[0].closeCode).toBe(4013);
    jasmine.clock().tick(500);
    sockets[1].open();
    const resent = sockets[1].sent
      .map((value) => JSON.parse(value) as { type: string })
      .filter((command) => command.type === 'run.start');
    expect(resent.length).toBe(1);
  });

  it('closes the socket when a server envelope cannot be validated', () => {
    let state: RealtimeConnectionState | undefined;
    service.onStateChange((next) => { state = next; });
    service.connect('conv-1');
    sockets[0].open();
    sockets[0].receive('{not-json');
    expect(sockets[0].closeCode).toBe(4002);
    expect(state).toBe('closed');
  });

  it('detects a stale connection without incoming heartbeats', () => {
    jasmine.clock().install();
    clockInstalled = true;
    service.connect('conv-1');
    sockets[0].open();
    service['lastIncomingAt'] = Date.now() - 50_000;
    jasmine.clock().tick(5_000);
    expect(sockets[0].closeCode).toBe(4408);
    jasmine.clock().uninstall();
    clockInstalled = false;
  });
});
