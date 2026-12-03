#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import sys,os

import datetime
import yaml
import couchdb
import zmq
from zmq.eventloop.zmqstream import ZMQStream
from tornado.ioloop import PeriodicCallback

# Reminder:  RPi.GPIO uses /dev/mem and requires root access, so that will not solve our GPIO issue
import usergpio

#usergpio.FAKE = True

GREEN = (0, 255, 0)
RED = (255, 0, 0)

KEEP_OPEN_DEFAULTS = {
    'max_time': 7200.0,     # Seconds
    'poll_interval': 0.05,  # Seconds
    'debounce': 0.2,        # Seconds the input must be stable before it is accepted
    'inverted': False,
    'led': 3,               # 1-based position in the LED string
    'led_color': 'G',       # usergpio.RGBTABLE key ('g' = dimmer green)
}

class card_watcher(object):
    mainloop = None
    config_file = None
    config = {}
    zmq_context = None
    relay_disable_timer = None
    fobblogdb = None
    led_timer = None
    heartbeat_timer = None
    heartbeat_counter = 0
    heartbeat_lit = False
    relay = None
    leds = None

    # Keep-open state
    keep_open_cfg = None
    keep_open_pin = None
    keep_open_poller = None
    keep_open_timer = None
    keep_open_active = False
    switch_stable = None    # Last debounced switch state (None = not sampled yet)
    switch_candidate = None # Raw state waiting to pass debounce
    switch_candidate_count = 0

    def __init__(self, config_file, mainloop):
        self.config_file = config_file
        self.mainloop = mainloop
        self.reload()
        print("Initialized")

    # --- Output derivation -------------------------------------------------
    # Relay and LEDs are always computed from state rather than set ad hoc by
    # individual timers; otherwise a card-pulse timer would lock the door in
    # the middle of a keep-open period, and the heartbeat would paint over the
    # keep-open green.

    def _update_relay(self):
        should_open = self.keep_open_active or self.relay_disable_timer is not None
        # Relay polarity: set(True) = locked (see original disable_relay)
        self.relay.set(not should_open)

    def _show_idle_leds(self):
        # Idle display = heartbeat on LED 1 plus the keep-open indicator on a
        # single LED. Composed into one frame so neither overwrites the other,
        # and the heartbeat keeps proving liveness during a 2 h keep-open.
        pattern = ['.'] * int(self.config['leds']['n'])
        if self.heartbeat_lit:
            pattern[0] = 'w'
        if self.keep_open_active:
            pattern[int(self.keep_open_cfg['led']) - 1] = self.keep_open_cfg['led_color']
        self.leds.setstr(''.join(pattern))

    def _cancel_timeout(self, handle):
        if handle is not None:
            self.mainloop.remove_timeout(handle)
        return None

    def _flash_leds(self, rgb, duration):
        # Cancel a pending flash so its timer cannot cut this one short
        self.led_timer = self._cancel_timeout(self.led_timer)
        self.leds.set_all_rgb(*rgb)
        self.led_timer = self.mainloop.call_later(duration, self.leds_off)

    def leds_off(self, *args):
        # Called from the flash timer: the flash is over, return to idle display
        self.led_timer = None
        self._show_idle_leds()
        return False

    def disable_relay(self, *args):
        # Card pulse ended; relay stays open if keep-open is still active
        self.relay_disable_timer = None
        self._update_relay()
        return False

    def hook_signals(self):
        """Hooks POSIX signals to correct callbacks, call only from the main thread!"""
        import signal as posixsignal
        posixsignal.signal(posixsignal.SIGTERM, self.quit)
        posixsignal.signal(posixsignal.SIGQUIT, self.quit)
        posixsignal.signal(posixsignal.SIGHUP, self.reload)

    def log(self, card_uid, card_valid, action=None):
        if not self.fobblogdb:
            self.reconnect_couchdb()
            if not self.fobblogdb:
                return False

        try:
            return self.fobblogdb.save({
                "card_uid": card_uid,
                "card_valid": card_valid,
                "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f"),
                "action": action or self.config['log']['action'],
            })
        except Exception as e:
            # TODO: catch couchdb/socket errors only
            print("log: got e=%s" % repr(e))
            return False

    def reconnect_couchdb(self):
        self.fobblogdb = None
        try:
            couch = couchdb.Server(self.config['log']['server'])
            self.fobblogdb = couch[self.config['log']['db']]
        except Exception as e:
            # TODO: catch socket errors only
            print("reconnect_couchdb: got e=%s" % repr(e))

    def _stop_timers(self):
        # Makes reload() idempotent: without this every SIGHUP started another
        # heartbeat chain and left stale relay/LED timers running.
        self.relay_disable_timer = self._cancel_timeout(self.relay_disable_timer)
        self.led_timer = self._cancel_timeout(self.led_timer)
        self.heartbeat_timer = self._cancel_timeout(self.heartbeat_timer)
        self.keep_open_timer = self._cancel_timeout(self.keep_open_timer)
        if self.keep_open_poller:
            self.keep_open_poller.stop()
            self.keep_open_poller = None

    def reload(self, *args):
        with open(self.config_file) as f:
            self.config = yaml.load(f, Loader=yaml.SafeLoader)

        self._stop_timers()
        # MANUAL: Reloading or restarting the service always ends keep-open and locks the door.
        # The switch must be turned OFF and ON again to resume keep-open.
        was_keep_open = self.keep_open_active
        self.keep_open_active = False

        self.reconnect_couchdb()
        if was_keep_open:
            # Keep the audit trail complete: every keep_open:start has an end event
            self.log(None, "KEEP_OPEN", action="keep_open:reload")

        # Init relay GPIO
        self.relay = usergpio.gpiopin(4, dir="out")
        self._update_relay()

        # Turn the LEDs off (and init the gpio for them)
        self.leds = usergpio.ledstring(data_pin=self.config['leds']['datapin'],
                                       clk_pin=self.config['leds']['clkpin'],
                                       n=self.config['leds']['n'])
        self._flash_leds((10,10,10), self.config['leds']['error']['time'])

        if self.zmq_context:
            self.zmq_context.destroy()
            self.zmq_context = None
        self.zmq_context = zmq.Context()
        self.zmq_socket = self.zmq_context.socket(zmq.SUB)
        self.zmq_socket.connect(self.config['gatekeeper_socket'])
        #subscribe all topics
        self.zmq_socket.setsockopt(zmq.SUBSCRIBE, b'')
        self.zmq_stream = ZMQStream(self.zmq_socket)
        self.zmq_stream.on_recv(self._on_recv)

        self.setup_keep_open()
        self.start_heartbeat()
        print("Config (re-)loaded")

    def _on_recv(self, packet):
        topic = packet[0].decode('ascii')
        data = packet[1:]

        print("_on_recv topic=%s, data=%s" % (topic, repr(data)))

        if topic == "OK":
            self.valid_card_seen(data[0].decode('ascii'))
            return

        # Other results are failures
        print("Card %s not valid (reason: %s)" % (data[0], topic))
        self._flash_leds(RED, self.config['leds']['error']['time'])

        self.log(data[0].decode('ascii'), topic)

    def valid_card_seen(self, card_uid):
        print("Card %s valid, activating relay for %d seconds" % (card_uid, self.config['relay']['time']))
        # Restart the pulse instead of stacking timers: previously the handle
        # was discarded, so an earlier swipe's timer could lock the door early.
        self.relay_disable_timer = self._cancel_timeout(self.relay_disable_timer)
        self.relay_disable_timer = self.mainloop.call_later(self.config['relay']['time'], self.disable_relay)
        self._update_relay()

        #LED indication
        self._flash_leds(GREEN, self.config['leds']['ok']['time'])

        self.log(card_uid, "OK")

    # --- Keep-open switch --------------------------------------------------
    # MANUAL: Keep-open switch. Turning the switch ON unlocks the door and LED 3
    # (keep_open.led) shows green. The door locks again when the switch is turned OFF, or after
    # keep_open.max_time (default 2 h), whichever comes first. After a timeout the
    # door stays locked until the switch is turned OFF and back ON. If the switch is
    # already ON when the service starts, nothing happens until it is cycled.
    # SERVICE_GUIDE: Configured in config.yml 'keep_open' (pin = BCM number, B1=22,
    # B2=23). Omit the section to disable. Events are logged to CouchDB with
    # action "keep_open:start", "keep_open:stop" and "keep_open:timeout".

    def setup_keep_open(self):
        cfg = self.config.get('keep_open')
        if not cfg:
            self.keep_open_cfg = None
            return
        self.keep_open_cfg = dict(KEEP_OPEN_DEFAULTS, **cfg)
        # Fail at startup rather than with an IndexError when the switch is turned on
        led = int(self.keep_open_cfg['led'])
        if not 1 <= led <= int(self.config['leds']['n']):
            raise ValueError("keep_open.led=%d outside LED string 1..%d" % (led, self.config['leds']['n']))
        if self.keep_open_cfg['led_color'] not in usergpio.RGBTABLE:
            raise ValueError("keep_open.led_color %r not in usergpio.RGBTABLE" % self.keep_open_cfg['led_color'])
        self.keep_open_pin = usergpio.gpiopin(int(self.keep_open_cfg['pin']), dir="in",
                                              inverted=bool(self.keep_open_cfg['inverted']))
        # Start with the current reading as the stable state, so a switch that is
        # already ON at startup does not count as an OFF->ON transition (fail-secure:
        # a power cut or reboot must not unlock the door on its own).
        self.switch_stable = bool(self.keep_open_pin.get())
        self.switch_candidate = self.switch_stable
        self.switch_candidate_count = 0
        if self.switch_stable:
            print("keep_open: switch is ON at startup, ignoring until it is cycled OFF->ON")

        # sysfs edge events arrive as POLLPRI, which the asyncio-backed Tornado
        # loop cannot wait on; polling a single byte at 20 Hz is negligible.
        poll_ms = float(self.keep_open_cfg['poll_interval']) * 1000.0
        self.keep_open_poller = PeriodicCallback(self._poll_keep_open, poll_ms)
        self.keep_open_poller.start()

    def _poll_keep_open(self):
        try:
            raw = bool(self.keep_open_pin.get())
        except (OSError, ValueError) as e:
            # Unreadable input is treated as OFF (fail-secure)
            print("keep_open: read failed e=%s" % repr(e))
            raw = False

        # Debounce: the RC filter on the board (~0.5 ms) is too short to absorb
        # mechanical contact bounce, so require N consecutive equal samples.
        needed = max(1, int(round(float(self.keep_open_cfg['debounce']) / float(self.keep_open_cfg['poll_interval']))))
        if raw != self.switch_candidate:
            self.switch_candidate = raw
            self.switch_candidate_count = 1
        else:
            self.switch_candidate_count += 1
        if self.switch_candidate_count < needed or raw == self.switch_stable:
            return

        self.switch_stable = raw
        if raw:
            self._keep_open_start()
        else:
            self._keep_open_stop(reason="stop")

    def _keep_open_start(self):
        max_time = float(self.keep_open_cfg['max_time'])
        print("keep_open: started, max %d s" % max_time)
        self.keep_open_active = True
        self.keep_open_timer = self._cancel_timeout(self.keep_open_timer)
        self.keep_open_timer = self.mainloop.call_later(max_time, self._keep_open_expired)
        # Actuate before logging: log() is a blocking CouchDB call
        self._update_relay()
        if self.led_timer is None:
            self._show_idle_leds()
        self.log(None, "KEEP_OPEN", action="keep_open:start")

    def _keep_open_expired(self, *args):
        self.keep_open_timer = None
        # Switch is still ON here; switch_stable stays True so only a fresh
        # OFF->ON transition can start a new period.
        self._keep_open_stop(reason="timeout")

    def _keep_open_stop(self, reason):
        if not self.keep_open_active:
            return
        print("keep_open: ended (%s)" % reason)
        self.keep_open_active = False
        self.keep_open_timer = self._cancel_timeout(self.keep_open_timer)
        if reason == "stop":
            # Switch turned OFF means "lock now": also cut any running card pulse
            self.relay_disable_timer = self._cancel_timeout(self.relay_disable_timer)
        self._update_relay()
        if self.led_timer is None:
            self._show_idle_leds()
        self.log(None, "KEEP_OPEN", action="keep_open:%s" % reason)

    # --- Heartbeat ---------------------------------------------------------

    def _get_heartbeat_time(self):
        k = self.heartbeat_counter % len(self.config['leds']['heartbeat']['time'])
        return (self.config['leds']['heartbeat']['time'][k])

    def start_heartbeat(self):
        self.heartbeat_counter = 0
        self.heartbeat_timer = self.mainloop.call_later(1, self.heartbeat_callback)

    def heartbeat_callback(self, *args):
        self.heartbeat_counter += 1

        # Odd counter values = LED on phase. Skip drawing while a flash owns the LEDs.
        self.heartbeat_lit = bool(self.heartbeat_counter % 2)
        if not self.led_timer:
            self._show_idle_leds()

        self.heartbeat_timer = self.mainloop.call_later(self._get_heartbeat_time(), self.heartbeat_callback)
        # TODO: we should probably zero out the hearbeat counter every once in a while
        if self.heartbeat_counter >= len(self.config['leds']['heartbeat']['time']):
            self.heartbeat_counter = 0

    def quit(self, *args):
        # This will close the sockets too
        if self.zmq_context:
            self.zmq_context.destroy()
        self.mainloop.stop()

    def run(self):
        print("Starting mainloop")
        self.mainloop.start()



if __name__ == '__main__':
    if len(sys.argv) < 2:
        print("Usage: card_watcher.py config.yml")
        sys.exit(1)
    #TODO: init GPIO and do seteuid() to non-root account after that
    from tornado import ioloop
    loop = ioloop.IOLoop.instance()
    instance = card_watcher(sys.argv[1], loop)
    instance.hook_signals()
    try:
        instance.run()
    except KeyboardInterrupt:
        instance.quit()
