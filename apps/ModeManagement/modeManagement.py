""" Mode Event Management

    Presence and time based house modes. Fires MODE_CHANGE events that Lightwand
    consumes, keeps the current mode in sync with events from other apps (fire
    detection, Lightwand GUI), and drives the alarm notifications, the MQTT door
    lock and the vacuums from presence.

    Mode names come from Lightwand's translations_lightmodes. Add
    'dependencies: mode_translation' to the app config so they load first.

    @Pythm / https://github.com/Pythm
"""
__version__ = "0.4.0"

import datetime
import json
import math
from typing import Any, Callable, Dict, List, Optional, Tuple

from appdaemon import adbase as ad

from translations_lightmodes import translations

from modeManagement_config import AlarmMedia, Person
from vacuum_manager import DEFAULT_MIN_BATTERY, UNAVAILABLE_STATES, VacuumControl, _as_list

# States of a triggered alarm sensor: binary sensors, switches and covers/doors
ALARM_STATES = ('on', 'open', 'opening')
ALARM_NOTIFICATION_PAUSE = 600  # seconds between alarm notifications
UNLOCK_ALARM_PAUSE = 20  # seconds without alarm notifications after a door unlock while nobody is home
UNLOCK_USER_WAIT = 2  # seconds to wait for the lock to report who unlocked it
UNLOCK_USER_WINDOW = 10  # seconds after an unlock in which a changed user is still that unlock
OWN_UNLOCK_WINDOW = 15  # seconds after the app's own UNLOCK in which an unlock is the app's
LOCK_DELAY = 10  # seconds from enabling auto relock until the door is locked
DEFAULT_LOCK_VERIFY = 30  # seconds after LOCK until the app checks that the door reported locked
UNLOCK_DELAY = 3  # seconds from disabling auto relock until the door is unlocked
SNAPSHOT_WRITE_DELAY = 2  # seconds. Home Assistant writes the snapshot file after the service call
MEDIA_START_DELAY = 8  # seconds. The amplifier needs time to switch source before playback
VOLUME_RESET_DELAY = 120  # seconds of alarm playback before the volume is set back to normal

# Agent gateway (agent_gateway, see _ask_agent)
AGENT_CHOICES = ('notify_critical', 'notify_normal')
AGENT_DEFAULT = 'notify_normal'
DEFAULT_AGENT_TIMEOUT = 90  # seconds the agent has to answer
AGENT_SAFETY_MARGIN = 30  # seconds after the timeout until the app stops waiting for the gateway

# Optional keys in notify_door_unlock, passed on to send_notification in the notify app
DELIVERY_KEYS = ('deliver', 'also_if_not_home', 'only_when_away', 'wait_until_home', 'max_wait_hours')

# Critical notification without a notify app: iOS reads push, Android the rest. notify_mobiles adds the same
CRITICAL_DATA = {
    'push': {
        'sound': {'name': 'default', 'critical': 1, 'volume': 1.0},
        'interruption-level': 'critical',
    },
    'ttl': 0,
    'priority': 'high',
    'channel': 'alarm_stream',
}

# Roles that keep the house out of away mode and silence the alarm.
MAIN_HOUSE_ROLES = ('adult', 'kid', 'family')
# Roles that unlock the door when they come home and stop the vacuums.
# The house counts as empty for the away path when nobody with one of these roles is home.
# 'family' (extended family) behaves like 'adult' here. The difference is the optional
# 'family' light mode, used as the normal mode when family is home without an adult.
ADULT_ROLES = ('adult', 'family')


def _parse_mode_and_room(mode: str) -> Tuple[str, Optional[str]]:
    """ Splits 'off_livingroom' into ('off', 'livingroom').
        Copy of the function in Lightwand. Keep the two in sync, both apps must read
        the same MODE_CHANGE event the same way.
    """
    if '_' not in mode:
        return mode, None
    modename, roomname = mode.split('_', 1)
    return modename, roomname


def _merge_critical(data:dict, critical:dict = CRITICAL_DATA) -> dict:
    """ Returns a copy of data with the critical payload added. Values already in data win. """
    merged = dict(data)
    for key, value in critical.items():
        if isinstance(value, dict):
            current = merged.get(key, {})
            merged[key] = _merge_critical(current, value) if isinstance(current, dict) else current
        else:
            merged.setdefault(key, value)
    return merged


class ModeManagement(ad.ADBase):
    """ One instance per house.

        All Home Assistant calls go through self.ADapi in HASS_namespace. MQTT is only
        used when MQTT_door_lock is set.
    """

    def initialize(self):
        """ Reads the app args, reads each state once and registers the listeners.
            The setup helpers run in dependency order: the mode at startup needs the
            vacation state and the input_text, the alarm needs the sensors.
        """
        self.ADapi = self.get_ad_api()

        # Namespaces for HASS and MQTT
        self.HASS_namespace:str = self.args.get('HASS_namespace', 'default')
        self.MQTT_namespace:str = self.args.get('MQTT_namespace', 'mqtt')

        self._setup_notification()
        self._setup_agent()
        self._setup_times()
        self._setup_vacation()
        self._setup_holidays()
        self._setup_presence()
        self._setup_alarm()
        self._setup_vacuum()
        self._setup_door_lock()

        # Update current mode to a Home Assistant input_text
        self.ha_light_mode_text:Optional[str] = self.args.get('HALightModeText', None)

        # Setting data
        self.current_mode:str = self._initial_mode()
        # True from the night until the door has been unlocked in the morning. Set from
        # the stored mode too, so a restart during the night still unlocks in the morning
        self._morning_unlock_pending:bool = self.current_mode.startswith(translations.night)
        if self.current_mode == translations.away:
            self.start_alarm()

        self._setup_schedule()

        # Listens for mode events
        self.ADapi.listen_event(self._mode_event, translations.MODE_CHANGE, namespace = self.HASS_namespace)

    def terminate(self) -> None:
        """ Drops the open questions to the agent. The normal notification has been sent already,
            and an answer that comes after a reload must not start a timer for the old app.
        """
        getattr(self, '_agent_questions', {}).clear()

    # ------------------------------------------------------------------
    # Setup helpers. Called once from initialize, in the order above
    # ------------------------------------------------------------------
    def _setup_notification(self) -> None:
        """ Notification receivers and the pause flags for alarm notifications and media. """
        self.notify_receiver:list = _as_list(self.args.get('notify_receiver', []))
        self.notify_app_name:Optional[str] = self.args.get('notify_app', None)
        self.notify_on_alarm:bool = True
        self.media_on_alarm:bool = True
        self._alarm_reset_timer = None
        self._media_reset_timer = None
        # When the running pauses end, so a new shorter pause never cuts a running one short
        self._alarm_pause_end:Optional[datetime.datetime] = None
        self._media_pause_end:Optional[datetime.datetime] = None

        # Who gets the "Door unlock" notification. also_if_not_home is for notify apps that do
        # not know only_when_away. In notify_mobiles only_when_away wins
        self.door_unlock_delivery:Dict[str, Any] = {'also_if_not_home': True, 'only_when_away': True}
        delivery = self.args.get('notify_door_unlock', None) or {}
        if not isinstance(delivery, dict):
            self.ADapi.log(
                f"{self.name}: notify_door_unlock must hold keys like only_when_away, got {delivery!r}. Ignored.",
                level = 'WARNING'
            )
            delivery = {}
        for key, value in delivery.items():
            if key not in DELIVERY_KEYS:
                self.ADapi.log(f"{self.name}: Unknown key {key} in notify_door_unlock. Ignored.", level = 'WARNING')
            elif value is not None:
                self.door_unlock_delivery[key] = value

    def _setup_agent(self) -> None:
        """ Optional ad-AgentGateway app that decides if a notification is critical. """
        self.agent_gateway_name:Optional[str] = self.args.get('agent_gateway', None)
        self._agent_questions:Dict[int, Dict[str, Any]] = {} # Open questions by number
        self._agent_question_number:int = 0
        self.agent_timeout_seconds:float = DEFAULT_AGENT_TIMEOUT
        timeout = self.args.get('agent_timeout_seconds', DEFAULT_AGENT_TIMEOUT)
        if (
            isinstance(timeout, (int, float))
            and not isinstance(timeout, bool)
            and math.isfinite(timeout)
            and timeout > 0
        ):
            self.agent_timeout_seconds = timeout
        else:
            self.ADapi.log(
                f"{self.name}: agent_timeout_seconds must be a number above 0, got {timeout!r}. "
                f"Using {DEFAULT_AGENT_TIMEOUT}.",
                level = 'WARNING'
            )

    def _setup_times(self) -> None:
        """ Times for the morning and night routines and the vacuum window. """
        self.morning_runtime:str = self._time_arg('morning_start_listen_time', '06:00:00')
        self.execute_morning:str = self._time_arg('execute_morning_at', '10:00:00')
        self.night_runtime:str = self._time_arg('night_start_listen_time', '22:00:00')
        self.execute_night:str = self._time_arg('execute_night_at', '02:00:00')
        self.vacuum_earliest:str = self._time_arg('vacuum_earliest_start', self.morning_runtime)
        self.vacuum_latest:str = self._time_arg('vacuum_latest_start', '18:00:00')
        self.ADapi.run_daily(self._vacuum_window_opened, self.vacuum_earliest)

    def _setup_vacation(self) -> None:
        """ Vacation switch from Home Assistant. Blocks the vacuums and means away at startup. """
        self.vacation:bool = False
        # away_state is the old name for vacation. It wins when both are set, so old
        # configs keep working unchanged. Do not "fix" the order.
        vacation_entity = self.args.get('away_state', None)
        if vacation_entity is None:
            vacation_entity = self.args.get('vacation', None)
        if vacation_entity is not None:
            state = self.ADapi.get_state(vacation_entity, namespace = self.HASS_namespace)
            if state is None:
                self.ADapi.log(f"{self.name}: vacation entity {vacation_entity} does not exist", level = 'WARNING')
        else:
            # Default entity, only used if it exists. One get_state gives both existence and value
            state = self.ADapi.get_state('input_boolean.vacation', namespace = self.HASS_namespace)
            if state is not None:
                vacation_entity = 'input_boolean.vacation'
        if vacation_entity is not None:
            self.vacation = state == 'on'
            self.ADapi.listen_state(self._vacation_changed, vacation_entity,
                namespace = self.HASS_namespace
            )

    def _setup_holidays(self) -> None:
        """ Holidays. Only loaded when country_code is set. """
        self.holidays = None
        country_code = self.args.get('country_code', None)
        if country_code:
            try:
                import holidays as holidays_lib
                self.holidays = holidays_lib.country_holidays(str(country_code).upper())
            except ImportError:
                self.ADapi.log(
                    f"{self.name}: Python package 'holidays' is not installed. Will fire morning every day.",
                    level = 'WARNING'
                )
            except Exception as exc:
                self.ADapi.log(
                    f"{self.name}: Could not find holidays for {country_code}. Will fire morning every day. {exc}",
                    level = 'WARNING'
                )

    def _setup_presence(self) -> None:
        """ Persons with trackers and optional outside switches for manual override. """
        self.presence: List[Person] = []
        for entry in _as_list(self.args.get('presence', [])):
            try:
                person = entry if isinstance(entry, Person) else Person(**entry)
            except Exception as exc:
                self.ADapi.log(f"{self.name}: Could not use presence entry {entry}. {exc}", level = 'ERROR')
                continue
            self.presence.append(person)

        self._person_by_entity:Dict[str, Person] = {}
        self._person_by_switch:Dict[str, Person] = {}
        for person in self.presence:
            self._person_by_entity[person.person_id] = person
            tracker_state = self.ADapi.get_state(person.person_id, namespace = self.HASS_namespace)
            if tracker_state is None:
                self.ADapi.log(f"{self.name}: {person.person_id} does not exist", level = 'WARNING')
            person.update_state(is_home = tracker_state == 'home')
            self.ADapi.listen_state(self._presence_changed, person.person_id, namespace = self.HASS_namespace)

            if person.outside_switch is not None:
                self._person_by_switch[person.outside_switch] = person
                switch_state = self.ADapi.get_state(person.outside_switch, namespace = self.HASS_namespace)
                if switch_state is None:
                    self.ADapi.log(f"{self.name}: {person.outside_switch} does not exist", level = 'WARNING')
                person.update_is_outside(is_outside = switch_state == 'on')
                self.ADapi.listen_state(self._outside_changed, person.outside_switch, namespace = self.HASS_namespace)

        self.keep_mode_when_outside:Optional[str] = self.args.get('keep_mode_when_outside', None)
        self.delay_before_setting_away:int = self.args.get('delay_before_setting_away', 0)
        self.away_handler:Optional[str] = None

        # Optional light mode for when extended family is home without any adult.
        # Replaces automagical as the normal daytime mode while that holds. Unset: no family mode
        self.family_mode:Optional[str] = None
        family_mode = self.args.get('family', None)
        if family_mode is not None:
            if isinstance(family_mode, str) and family_mode.strip():
                self.family_mode = family_mode
            else:
                self.ADapi.log(
                    f"{self.name}: family must be a non-empty light mode name, got {family_mode!r}. Ignored.",
                    level = 'WARNING'
                )

    def _setup_alarm(self) -> None:
        """ Sensors that notify (with optional camera picture and media) when nobody is home. """
        self.alarmsensors:List[str] = []
        self.alarm_cameras:Dict[str, str] = {}
        self.alarm_no_media:set = set() # Sensors that only notify, without alarm_media
        default_camera = self.args.get('alarm_camera', None)
        for item in _as_list(self.args.get('alarmsensors', [])):
            if isinstance(item, dict):
                sensor = item.get('sensor', None)
                camera = item.get('camera', default_camera)
                play_media = item.get('play_media', True)
            else:
                sensor = item
                camera = default_camera
                play_media = True
            if not sensor:
                self.ADapi.log(f"{self.name}: alarmsensors entry {item} has no sensor", level = 'WARNING')
                continue
            self.alarmsensors.append(sensor)
            if not play_media:
                self.alarm_no_media.add(sensor)
            if camera:
                self.alarm_cameras[sensor] = camera
        self.sensor_handle:list = []
        self.alarm_active:bool = False

        # One dict or a list of dicts in YAML. A bad entry is logged and skipped, the rest still play
        self.alarm_media:List[AlarmMedia] = []
        for entry in _as_list(self.args.get('alarm_media', [])):
            try:
                media = entry if isinstance(entry, AlarmMedia) else AlarmMedia(**entry)
            except Exception as exc:
                self.ADapi.log(f"{self.name}: Could not use alarm_media entry {entry}. {exc}", level = 'ERROR')
                continue
            self.alarm_media.append(media)

        # Optional: save snapshots to a folder with utils_apps from Pythm_AppdaemonApps
        # Without it the camera picture is fetched by the mobile app from the camera entity.
        self.snapshot_directory = self.args.get('snapshot_directory', None)
        self.snapshot_keep_days = self.args.get('snapshot_keep_days', None)
        self._save_image = None
        if self.snapshot_directory:
            try:
                from utils_apps import save_image_with_timestamp
                self._save_image = save_image_with_timestamp
            except ImportError:
                self.ADapi.log(
                    f"{self.name}: snapshot_directory is set, but utils_apps from Pythm_AppdaemonApps "
                    "is not installed. Using the camera proxy instead.",
                    level = 'WARNING'
                )

    def _setup_vacuum(self) -> None:
        """ Vacuum robots. Either handled here or by the VacuumManager app through an event. """
        self.vacuum_control:Optional[VacuumControl] = None
        if self.args.get('vacuum', None):
            self.vacuum_control = VacuumControl(
                self.ADapi,
                self.HASS_namespace,
                self.args['vacuum'],
                self.args.get('prevent_vacuum', []),
                self.args.get('vacuum_min_battery', DEFAULT_MIN_BATTERY),
            )
        self.vacuum_event:Optional[str] = self.args.get('vacuum_event', None)

    def _setup_door_lock(self) -> None:
        """ MQTT door lock. Disabled when the MQTT plugin is missing. """
        self.mqtt_door_lock:list = _as_list(self.args.get('MQTT_door_lock', []))
        self.unlock_door_when_home:bool = bool(self.args.get('unlock_door_when_home', False))
        self.mqtt:Optional[Any] = None
        # Seconds to wait for the lock to report locked after LOCK. 0 turns the check off
        self.lock_verify_seconds:int = int(self.args.get('lock_verify_seconds', DEFAULT_LOCK_VERIFY))
        self._lock_timer = None
        self._unlock_timer = None
        self._lock_verify_timer = None
        self._lock_sent_at:Optional[datetime.datetime] = None
        self._lock_retried:bool = False
        # Per door topic: locked, last_unlock_user, last_unlock_source, unlocked_at, locked_at
        self._door_state:Dict[str, Dict[str, Any]] = {}
        self._unlock_notify_timers:Dict[str, Any] = {}
        self._own_unlock_at:Optional[datetime.datetime] = None
        if self.mqtt_door_lock:
            self.mqtt = self.get_plugin_api("MQTT")
            if self.mqtt is None:
                self.ADapi.log(f"{self.name}: MQTT plugin not found. Door lock is disabled.", level = 'WARNING')
                self.mqtt_door_lock = []
        for door in self.mqtt_door_lock:
            # Same namespace as the listen and the publishes, so a broker that is not
            # in the plugin's own namespace gets subscribe, listen and publish together
            self.mqtt.mqtt_subscribe(door, namespace = self.MQTT_namespace)
            self.mqtt.listen_event(self._mqtt_doorlock_event, "MQTT_MESSAGE",
                topic = door,
                namespace = self.MQTT_namespace
            )

    def _setup_schedule(self) -> None:
        """ Daily timers for the morning and night routines. Needs current_mode. """
        # Morning routine
        self.morning_handler:list = []
        self.morning_sensors:list = _as_list(self.args.get('morning_sensors', []))
        self.turn_on_in_the_morning:list = _as_list(self.args.get('turn_on_in_the_morning', []))

        self.ADapi.run_daily(self._waiting_for_morning, self.morning_runtime)
        # AppDaemon may start inside the morning window after the daily timer has
        # already fired today, so run the catch-up once here.
        if (
            self.ADapi.now_is_between(self.morning_runtime, self.execute_morning)
            and self.current_mode.startswith(translations.night)
        ):
            self._waiting_for_morning()
        self.ADapi.run_daily(self._good_day_now, self.execute_morning)

        self.morning_to_day:str = self.execute_morning
        if self.args.get('morning_to_normal', None) is not None:
            morning_to_normal = self._time_arg('morning_to_normal', self.execute_morning)
            self.morning_to_day = morning_to_normal
            self.ADapi.run_daily(self._change_morning_to_day, morning_to_normal)

        # Night routine
        self.night_handler:list = []
        self.turn_off_at_night:list = _as_list(self.args.get('turn_off_at_night', []))
        self.night_sensors:list = _as_list(self.args.get('night_sensors', []))

        self.ADapi.run_daily(self._waiting_for_night, self.night_runtime)
        # Same catch-up for the night window after a restart.
        # Only plain night counts: a night variant (night_kids) still gets the listeners,
        # and _good_night_now still fires plain night for the whole house. Intended.
        if (
            self.ADapi.now_is_between(self.night_runtime, self.execute_night)
            and self.current_mode != translations.night
        ):
            self._waiting_for_night()
        self.ADapi.run_daily(self._good_night_now, self.execute_night)

    def _time_arg(self, key:str, default:str) -> str:
        """ Returns the time from args if AppDaemon can parse it, else the default. """
        value = self.args.get(key, default)
        # PyYAML reads an unquoted 22:00:00 as the YAML 1.1 sexagesimal int 79200.
        # Turn seconds since midnight back into a time string. Out of range falls
        # through to parse_time, which rejects it with the warning below
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 86400:
            value = str(datetime.timedelta(seconds = value)).zfill(8)
        try:
            self.ADapi.parse_time(value)
        except Exception as exc:
            self.ADapi.log(
                f"{self.name}: Not able to convert {key}: {value}. Using {default}. Error: {exc}",
                level = 'WARNING'
            )
            return default
        return value

    def _initial_mode(self) -> str:
        """ Mode at startup. Vacation is away, then the input_text, else the time of day.
            'fire' is never a real mode (see _mode_event), so a stale 'fire' in the
            input_text after a restart is ignored.
            A stored normal mode (automagical or the family mode) is re-evaluated against
            presence, since who is home may have changed while the app was down.
        """
        if self.vacation:
            return translations.away
        if self.ha_light_mode_text:
            text = self.ADapi.get_state(self.ha_light_mode_text, namespace = self.HASS_namespace)
            if text not in UNAVAILABLE_STATES and text != '' and text != translations.fire:
                if text in (translations.automagical, self.family_mode):
                    return self._normal_mode()
                return str(text)
        if self.ADapi.now_is_between(self.execute_night, self.morning_runtime):
            return translations.night
        return self._normal_mode()

    # ------------------------------------------------------------------
    # Presence helpers. Counted from the persons, so the numbers cannot drift
    # ------------------------------------------------------------------
    def _count(self, *roles:str) -> int:
        """ Number of persons with one of roles who are home and not marked outside. """
        return sum(1 for person in self.presence if person.role in roles and person.is_home())

    def anyone_home(self) -> bool:
        """ True if any person, whatever the role, is home and not marked outside.
            Public: FireAlarm in Pythm_AppdaemonApps calls this through get_app.
        """
        return any(person.is_home() for person in self.presence)

    def _anyone_at_main_house_home(self) -> bool:
        """ True if an adult, kid or family member is home. Tenants and housekeepers do not count. """
        return self._count(*MAIN_HOUSE_ROLES) > 0

    def _any_adult_home(self) -> bool:
        """ True if an adult or family member is home. The one rule for "the house is
            empty enough to lock the door and start the vacuums": kids do not count.
        """
        return self._count(*ADULT_ROLES) > 0

    def _family_mode_active(self) -> bool:
        """ True when a family mode is configured, a family member is home and no adult is home.
            Kids, tenants and housekeepers do not matter.
        """
        return (
            self.family_mode is not None
            and self._count('adult') == 0
            and self._count('family') > 0
        )

    def _normal_mode(self) -> str:
        """ The normal daytime mode: the family mode while _family_mode_active, else automagical.
            Every site that returns the house to normal goes through here.
        """
        if self._family_mode_active():
            return self.family_mode
        return translations.automagical

    def _sync_family_mode(self) -> None:
        """ Switches between automagical and the family mode after a presence change.
            Only those two modes are touched. Morning, night, away and wash are left
            alone, they return to normal through _normal_mode later.
        """
        if self.family_mode is None:
            return
        if self.current_mode not in (translations.automagical, self.family_mode):
            return
        normal = self._normal_mode()
        if self.current_mode != normal:
            self._set_mode(normal)

    def _in_vacuum_window(self) -> bool:
        """ True when the vacuums may start: not on vacation and inside vacuum_earliest/latest. """
        return (
            not self.vacation
            and self.ADapi.now_is_between(self.vacuum_earliest, self.vacuum_latest)
        )

    def _outside_mode_blocks_away(self) -> bool:
        """ True while the keep_mode_when_outside switch is on. Away mode and vacuums wait. """
        return (
            self.keep_mode_when_outside is not None
            and self.ADapi.get_state(self.keep_mode_when_outside, namespace = self.HASS_namespace) == 'on'
        )

    def _kids_asleep_at_night(self) -> bool:
        """ True when kids are home in night mode inside the night window.
            Night mode is kept and the vacuums are not started.
        """
        return (
            self.current_mode.startswith(translations.night)
            and self.ADapi.now_is_between(self.night_runtime, self.morning_runtime)
            and self._count('kid') > 0
        )

    def _vacuum_window_opened(self, **kwargs) -> None:
        """ Daily timer at vacuum_earliest_start. If the last adult left before the window
            opened, _set_away_mode found it closed and started nothing, so start here.
            Same rules as when the last adult leaves. start_vacuum skips vacuums that are
            not docked, so a vacuum already cleaning is left alone.
        """
        if not self._in_vacuum_window():
            return
        if self._any_adult_home():
            return
        if self._outside_mode_blocks_away() or self._kids_asleep_at_night():
            return
        self.ADapi.log(f"{self.name}: Vacuum window opened and no adult is home. Starting vacuums.", level = 'INFO')
        self.start_vacuum()

    def _timer_active(self, handle) -> bool:
        """ True if handle is a run_in timer that has not fired yet. Safe to call with None. """
        return handle is not None and self.ADapi.timer_running(handle)

    def _cancel_timer(self, handle) -> None:
        """ Cancels a run_in timer. Safe to call with None or a timer that already fired,
            silent makes AppDaemon skip the warning for an unknown handle.
        """
        if handle is not None:
            self.ADapi.cancel_timer(handle, silent = True)

    def _notify(self, **kwargs) -> None:
        """ Sends notification with the notify app from args or Home Assistant notify.
            message_recipient defaults to notify_receiver for both paths.
            Home Assistant notify does not know who is home, so only critical is used there.
        """
        kwargs.setdefault('message_recipient', self.notify_receiver)
        if self.notify_app_name is not None:
            notify_app = self.ADapi.get_app(self.notify_app_name)
            if notify_app is not None:
                notify_app.send_notification(**kwargs)
                return
            self.ADapi.log(
                f"{self.name}: notify_app {self.notify_app_name} not found. Using Home Assistant notify.",
                level = 'WARNING'
            )
        message_title = kwargs.get('message_title', 'Home Assistant')
        data = kwargs.get('data', {'clickAction' : 'noAction'})
        if kwargs.get('critical', False):
            data = _merge_critical(data)
        for receiver in _as_list(kwargs['message_recipient']):
            self.ADapi.call_service(f'notify/{receiver}',
                title = message_title,
                message = kwargs['message'],
                data = data,
                namespace = self.HASS_namespace
            )

    def _ask_agent(
        self, kind:str, context:Dict[str, Any], notification:Dict[str, Any],
        still_true:Optional[Callable[[], bool]] = None
    ) -> None:
        """ Asks the agent gateway if a notification that has just been sent should be critical.
            If so it is sent again with the same tag, so it replaces the first one on the phone.
            The alert itself never waits for the agent: without a gateway, without an answer and
            on every error nothing more happens.
            still_true is called before the critical notification. False: the reason is gone.
        """
        if not self.agent_gateway_name:
            return
        gateway = self.ADapi.get_app(self.agent_gateway_name)
        if gateway is None:
            self.ADapi.log(
                f"{self.name}: agent_gateway {self.agent_gateway_name} is not running. {kind} is not asked.",
                level = 'WARNING'
            )
            return

        self._agent_question_number += 1
        number = self._agent_question_number
        # The gateway drops its open questions when it is reloaded, so the app has its own timer
        self._agent_questions[number] = {
            'kind': kind,
            'notification': notification,
            'still_true': still_true,
            'timer': self.ADapi.run_in(
                self._agent_no_answer, self.agent_timeout_seconds + AGENT_SAFETY_MARGIN, number = number
            ),
        }

        def callback(decision, extra = None) -> None:
            # Runs in the thread of the gateway: hand over to the thread of this app
            if number in self._agent_questions:
                self.ADapi.run_in(self._agent_decision, 0, number = number, decision = decision, extra = extra)

        try:
            gateway.request(
                source = self.name,
                kind = kind,
                context = dict(context, message = notification['message']),
                choices = list(AGENT_CHOICES),
                default = AGENT_DEFAULT,
                callback = callback,
                timeout_seconds = self.agent_timeout_seconds,
            )
        except Exception as exc:
            self._cancel_timer(self._agent_questions.pop(number)['timer'])
            self.ADapi.log(
                f"{self.name}: agent_gateway {self.agent_gateway_name} could not be asked about {kind}. {exc}",
                level = 'WARNING'
            )

    def _agent_no_answer(self, **kwargs) -> None:
        """ The gateway never called back. The normal notification stands. """
        question = self._agent_questions.pop(kwargs['number'], None)
        if question is not None:
            self.ADapi.log(f"{self.name}: No answer from the agent gateway about {question['kind']}.", level = 'WARNING')

    def _agent_decision(self, **kwargs) -> None:
        """ The answer from the gateway. Only notify_critical does anything. """
        question = self._agent_questions.pop(kwargs['number'], None)
        if question is None:
            return # Answered already
        self._cancel_timer(question['timer'])
        if kwargs['decision'] != 'notify_critical':
            return
        still_true = question['still_true']
        if still_true is not None and not still_true():
            self.ADapi.log(
                f"{self.name}: The agent chose critical for {question['kind']}, but it is solved. Not sent again.",
                level = 'INFO'
            )
            return
        notification = dict(question['notification'], critical = True)
        extra = kwargs['extra']
        text = extra.get('message', None) if isinstance(extra, dict) else None
        if isinstance(text, str) and text.strip():
            notification['message'] = text
        self._notify(**notification)

    def _fire_mode(self, mode:str) -> None:
        """ Fires MODE_CHANGE. _mode_event stores the mode when the event comes back. """
        self.ADapi.fire_event(translations.MODE_CHANGE, mode = mode, namespace = self.HASS_namespace)

    def _set_mode(self, mode:str) -> None:
        """ Sets current_mode now and fires MODE_CHANGE.
            _mode_event stores the mode too, but only when the event comes back from
            AppDaemon. Callers that check current_mode on the next lines need it set now.
        """
        self.current_mode = mode
        self._fire_mode(mode)

    def _write_mode_text(self, value:str) -> None:
        """ Shows value in the HALightModeText input_text, if configured. """
        if self.ha_light_mode_text:
            self.ADapi.call_service('input_text/set_value',
                value = value,
                entity_id = self.ha_light_mode_text,
                namespace = self.HASS_namespace
            )

    # ------------------------------------------------------------------
    # Mode events
    # ------------------------------------------------------------------
    def _mode_event(self, event_name, data, **kwargs) -> None:
        """ Listens to mode events and reacts on night, morning, normal.
            Also updates the input_text with mode.
        """
        mode = data.get('mode', None)
        if not isinstance(mode, str) or not mode:
            return
        # The family mode is a house mode even if its name contains '_', so it is
        # matched before the room parsing
        if self.family_mode is not None and mode == self.family_mode:
            modename, roomname = mode, None
        else:
            modename, roomname = _parse_mode_and_room(mode)

        ## Transition from night to morning ##
        # The family mode counts as normal here. With no family mode, None never matches
        if (
            self.current_mode.startswith(translations.night)
            and self.ADapi.now_is_between(self.morning_runtime, self.execute_morning)
            and modename in (translations.automagical, translations.morning, self.family_mode)
        ):
            if self.morning_sensors:
                # With morning sensors the first sensor unlocks the door (_waking_up), so a
                # button in a bedroom or a phone can wake the house without opening the door.
                # The sensors keep listening for that unlock
                self._turn_on_morning_items()
            else:
                self._morning_actions()

        ## Transition to main "Night" mode ##
        if roomname is None and modename.startswith(translations.night):
            if self.ADapi.now_is_between(self.night_runtime, self.execute_night):
                self._night_actions()
            elif self.ADapi.now_is_between(self.night_runtime, self.morning_runtime):
                # After execute_night_at a night mode still locks the door (never unlocks),
                # until the morning sensors start listening. turn_off_at_night is not
                # repeated: a night light mode going back to night must not turn it off again
                self._set_auto_relock(True)

        ## Main "Away" mode ##
        # The full mode, not modename: a room mode like away_kitchen must not arm the house
        if mode == translations.away:
            self.start_alarm()
            self._morning_unlock_pending = False

            self._set_auto_relock(True)

        ## False alarm from your fire detection app ##
        ## Re-fires the mode from before the fire. The false alarm itself is never stored
        elif mode == translations.false_alarm:
            self._fire_mode(self.current_mode)
            return

        ## Fire detected from your fire detection app ##
        ## Updates input_text but not the current_mode so it can go back to previous if false alarm
        elif mode == translations.fire:
            self._write_mode_text(translations.fire)
            return

        # Store mode to current_mode. Room modes like off_kitchen do not change the house mode
        if roomname is None:
            if modename == translations.reset:
                # Lightwand resets itself, so only store the mode. The family mode
                # (if configured) returns with the next presence change.
                self.current_mode = translations.automagical
            else:
                self.current_mode = modename
            if self.current_mode.startswith(translations.night):
                self._morning_unlock_pending = True

            # Update input_text do display in GUI
            self._write_mode_text(self.current_mode)

    # ------------------------------------------------------------------
    # Morning and Night handling
    # ------------------------------------------------------------------
    def _cancel_handles(self, handles:list) -> None:
        """ Cancels a list of listen_state handles.
            silent makes AppDaemon return False instead of warning for an unknown handle
        """
        for handle in handles:
            self.ADapi.cancel_listen_state(handle, silent = True)

    def _morning_actions(self) -> None:
        """ What happens when the house goes from night to morning or normal: the
            turn_on_in_the_morning items go on, the morning sensors stop listening and
            the door unlocks (only with unlock_door_when_home).
            Used by the execute_morning_at fallback, and by mode events when no
            morning_sensors are configured.
            Idempotent: items already on are skipped and _set_auto_relock restarts
            the pending unlock instead of stacking a second one.
        """
        self._turn_on_morning_items()
        self._cancel_listening_for_morning()
        self._morning_unlock_pending = False
        self._set_auto_relock(False)

    def _turn_on_morning_items(self) -> None:
        """ Turns on the turn_on_in_the_morning items that are exactly off. """
        for item in self.turn_on_in_the_morning:
            if self.ADapi.get_state(item, namespace = self.HASS_namespace) == 'off':
                self.ADapi.call_service('homeassistant/turn_on',
                    entity_id = item,
                    namespace = self.HASS_namespace
                )

    def _night_actions(self) -> None:
        """ What happens when the house goes to night: the turn_off_at_night items go
            off, the night sensors stop listening and the door locks.
            Idempotent: items already off are skipped and _set_auto_relock leaves a
            pending lock alone.
        """
        for item in self.turn_off_at_night:
            if self.ADapi.get_state(item, namespace = self.HASS_namespace) == 'on':
                self.ADapi.call_service('homeassistant/turn_off',
                    entity_id = item,
                    namespace = self.HASS_namespace
                )
        self._cancel_listening_for_night()
        self._set_auto_relock(True)

    def _cancel_listening_for_morning(self) -> None:
        """ Cancels the listen for morning handler. """
        self._cancel_handles(self.morning_handler)
        self.morning_handler = []

    def _cancel_listening_for_night(self) -> None:
        """ Cancels the listen for night handler. """
        self._cancel_handles(self.night_handler)
        self.night_handler = []

    def _waiting_for_morning(self, **kwargs) -> None:
        """ Starts listening for sensors activating morning/normal mode.
            Also resets the keep_mode_when_outside switch for the new day.
        """
        if self.current_mode != translations.away:
            if self.keep_mode_when_outside is not None:
                self.ADapi.call_service('homeassistant/turn_off',
                    entity_id = self.keep_mode_when_outside,
                    namespace = self.HASS_namespace
                )

            self._cancel_listening_for_morning()
            for sensor in self.morning_sensors:
                handler = self.ADapi.listen_state(self._waking_up, sensor,
                    new = 'on',
                    namespace = self.HASS_namespace
                )
                self.morning_handler.append(handler)

    def _waiting_for_night(self, **kwargs) -> None:
        """ Starts listening for sensors activating night. """
        self._cancel_listening_for_night()
        for sensor in self.night_sensors:
            handler = self.ADapi.listen_state(self._going_to_bed, sensor,
                new = 'on',
                namespace = self.HASS_namespace
            )
            self.night_handler.append(handler)

    def _change_morning_to_day(self, **kwargs) -> None:
        """ Changes mode from morning to normal at given time. """
        if self.current_mode == translations.morning:
            self._fire_mode(self._normal_mode())

    def wake_mode(self) -> str:
        """ The mode for a house that wakes up now: morning on workdays until
            morning_to_normal, else the normal mode (automagical or the family mode).
            Public: wall switch apps call it through get_app, so a button in a bedroom
            sets the same mode as the morning sensors. See LLM_CONTROLLERS.md.
        """
        if (
            self.ADapi.now_is_between(self.execute_night, self.morning_to_day)
            and not self._is_holiday()
        ):
            return translations.morning
        return self._normal_mode()

    def _waking_up(self, entity, attribute, old, new, **kwargs) -> None:
        """ Reacts to the first morning sensor. Sets the wake mode while the house is
            still in night (or another mode), but keeps morning or normal that a
            button or phone has set already. Unlocks the door when the house was in
            night since the last morning unlock (only with unlock_door_when_home).
        """
        self._cancel_listening_for_morning()
        if self.current_mode == translations.away:
            return
        if self.current_mode not in (translations.morning, translations.automagical, self.family_mode):
            self._fire_mode(self.wake_mode())
        if self._morning_unlock_pending:
            self._morning_unlock_pending = False
            self._set_auto_relock(False)

    def _going_to_bed(self, entity, attribute, old, new, **kwargs) -> None:
        """ Reacts to night sensors. Not in away mode. """
        if self.current_mode != translations.away:
            self._fire_mode(translations.night)
        self._cancel_listening_for_night()

    def _good_day_now(self, **kwargs) -> None:
        """ Change to normal day light at this time if mode is night or morning. """
        if self.current_mode.startswith(translations.night):
            self._fire_mode(self._normal_mode())
            # The echo from Home Assistant lands after execute_morning_at, so the window
            # check in _mode_event skips the actions at the exact boundary. Run them here
            self._morning_actions()
        elif self.current_mode == translations.morning:
            # Morning already ran the actions when it started
            self._fire_mode(self._normal_mode())
        self._cancel_listening_for_morning()
        # The morning is over. A door still waiting for a sensor stays as it is
        self._morning_unlock_pending = False

    def _good_night_now(self, **kwargs) -> None:
        """ Change to night at the given time.
            A night variant (night_kids) is not plain night, so the whole house is
            still sent to night here. Intended.
        """
        if (
            self.current_mode != translations.away
            and self.current_mode != translations.night
        ):
            self._fire_mode(translations.night)
            # Same boundary problem as _good_day_now: the echo lands after
            # execute_night_at and _mode_event skips the actions. Run them here
            self._night_actions()
        self._cancel_listening_for_night()

    def _is_holiday(self) -> bool:
        """ True on holidays and weekends. Always False without country_code. """
        if self.holidays is None:
            return False
        today = self.ADapi.get_now().date()
        return today in self.holidays or today.weekday() > 4

    # ------------------------------------------------------------------
    # Door functions
    # ------------------------------------------------------------------
    def _publish_to_doors(self, suffix:str, payload:str) -> None:
        """ Publishes payload to <door><suffix> for every MQTT door. """
        for door in self.mqtt_door_lock:
            self.mqtt.mqtt_publish(
                topic = str(door) + suffix,
                payload = payload,
                namespace = self.MQTT_namespace
            )

    def _set_auto_relock(self, enable:bool) -> None:
        """ Enables auto relock and locks the door after LOCK_DELAY, or disables auto
            relock and unlocks the door after UNLOCK_DELAY.
            Unlocking is only done with unlock_door_when_home. The opposite pending
            action is cancelled. A pending lock is left alone (so repeated calls do not
            push the lock out), but a pending unlock is always restarted: disabling auto
            relock does not unlock the door by itself, so the unlock command must go out.
        """
        if not self.mqtt_door_lock:
            return
        if not enable and not self.unlock_door_when_home:
            return
        if enable:
            self._cancel_timer(self._unlock_timer)
            self._unlock_timer = None
            if self._timer_active(self._lock_timer):
                return # Already on its way
        else:
            self._cancel_timer(self._lock_timer)
            self._lock_timer = None
            # An intended unlock must never be followed by a re-lock from the check
            self._cancel_timer(self._lock_verify_timer)
            self._lock_verify_timer = None
            self._lock_sent_at = None
            self._cancel_timer(self._unlock_timer) # Restart instead of stacking timers

        self._publish_to_doors("/set/auto_relock", "true" if enable else "false")
        if enable:
            self._lock_timer = self.ADapi.run_in(self._lock_door, LOCK_DELAY)
        else:
            # Any unlock by the app is also this morning's unlock
            self._morning_unlock_pending = False
            self._unlock_timer = self.ADapi.run_in(self._unlock_door, UNLOCK_DELAY)

    def _lock_door(self, **kwargs) -> None:
        """ Locks the MQTT doors. Timer callback from _set_auto_relock(True). """
        self._lock_timer = None
        self._publish_to_doors("/set", "LOCK")
        self._lock_retried = False
        self._start_lock_verify()

    def _start_lock_verify(self) -> None:
        """ After LOCK: checks lock_verify_seconds later that the lock reported locked. """
        if self.lock_verify_seconds <= 0:
            return
        self._cancel_timer(self._lock_verify_timer)
        self._lock_sent_at = self.ADapi.get_now()
        self._lock_verify_timer = self.ADapi.run_in(self._verify_lock, self.lock_verify_seconds)

    def _doors_not_locked(self) -> List[str]:
        """ The doors that did not follow the last LOCK. Empty when the app has unlocked since.
            A door counts as not locked when it has reported unlocked and has not reported
            locked since the LOCK was sent. A door that never reported (unknown state) is
            skipped, because a lock that is already locked may not report anything.
            A person who unlocks after the lock reported locked is left alone.
        """
        if self._lock_sent_at is None:
            return []
        failed = []
        for door in self.mqtt_door_lock:
            state = self._door_state.get(str(door))
            if state is None or state['locked']:
                continue
            locked_at = state.get('locked_at')
            if locked_at is None or locked_at < self._lock_sent_at:
                failed.append(str(door))
        return failed

    def _verify_lock(self, **kwargs) -> None:
        """ Checks the doors after LOCK, see _doors_not_locked.
            First failure: LOCK is sent once more to the doors that failed. Second failure:
            WARNING and a notification, nothing more is sent to the lock.
        """
        self._lock_verify_timer = None
        failed = self._doors_not_locked()
        if not failed:
            return
        doors = ', '.join(failed)
        if self._lock_retried:
            self.ADapi.log(f"{self.name}: door {doors} did not report locked after LOCK was sent twice.", level = 'WARNING')
            notification = {
                'message': f"The door did not lock: {doors}",
                'message_title': "Door not locked",
                'also_if_not_home': True,
                'data': {'tag' : 'door_lock_failed'},
            }
            self._notify(**notification)
            self._ask_agent(
                kind = 'door_not_locked',
                context = {
                    'doors': failed,
                    'mode': self.current_mode,
                    'persons_home': [person.person_id for person in self.presence if person.is_home()],
                },
                notification = notification,
                still_true = lambda: any(door in failed for door in self._doors_not_locked())
            )
            return
        self.ADapi.log(f"{self.name}: door {doors} did not report locked {self.lock_verify_seconds} s after LOCK. Sending LOCK again.", level = 'WARNING')
        self._lock_retried = True
        for door in failed:
            self.mqtt.mqtt_publish(topic = door + "/set", payload = "LOCK", namespace = self.MQTT_namespace)
        self._start_lock_verify()

    def _unlock_door(self, **kwargs) -> None:
        """ Unlocks the MQTT doors. Timer callback from _set_auto_relock(False). """
        self._unlock_timer = None
        # Already unlocked (auto relock is off, so it stays that way): nothing to send.
        # An unknown state (no message yet since start) still sends
        if all(
            self._door_state.get(str(door), {}).get('locked') is False
            for door in self.mqtt_door_lock
        ):
            return
        self._own_unlock_at = self.ADapi.get_now()
        self._publish_to_doors("/set", "UNLOCK")

    def _mqtt_doorlock_event(self, event_name, data, **kwargs) -> None:
        """ Listens to MQTT door messages. Zigbee2MQTT publishes the whole cached device
            state on every attribute report, and the lock reports its state and its
            last_unlock_* fields separately. So the app keeps the last known state per
            door and reacts to changes only:
            - LOCK -> UNLOCK: pauses the alarm if nobody is home and waits
              UNLOCK_USER_WAIT seconds for the lock to report who unlocked.
            - last_unlock_user or last_unlock_source changing while the door is unlocked
              (within UNLOCK_USER_WINDOW seconds): notifies at once with that user.
            - Otherwise, when the wait ends, notifies with the user the lock has reported
              (unlocks with last_unlock_source 'self' are not notified).
            The first message after a start only stores the state.
        """
        try:
            payload = json.loads(data['payload'])
        except Exception as e:
            self.ADapi.log(f"Could not get payload from topic for {data}. Exception: {e}", level = 'DEBUG')
            return
        if not isinstance(payload, dict):
            return
        state = payload.get('state')
        if state not in ('LOCK', 'UNLOCK'):
            return
        topic = str(data.get('topic', ''))
        locked:bool = state == 'LOCK'
        user = payload.get('last_unlock_user', None)
        user = None if user is None else str(user)
        source = payload.get('last_unlock_source', None)

        prev = self._door_state.get(topic)
        self._door_state[topic] = {
            'locked': locked,
            'user': user,
            'source': source,
            'unlocked_at': prev['unlocked_at'] if prev else None,
            # When the lock last reported locked. _verify_lock compares it with the LOCK it sent
            'locked_at': self.ADapi.get_now() if locked else (prev['locked_at'] if prev else None)
        }
        if prev is None:
            return  # First message (possibly retained): nothing has changed yet

        if locked:
            self._cancel_timer(self._unlock_notify_timers.pop(topic, None))
            return

        now = self.ADapi.get_now()
        if prev['locked']:
            self._door_state[topic]['unlocked_at'] = now
            self._door_unlocked(topic)
        elif (
            (user != prev['user'] or source != prev['source'])
            and prev['unlocked_at'] is not None
            and (now - prev['unlocked_at']).total_seconds() <= UNLOCK_USER_WINDOW
        ):
            self._cancel_timer(self._unlock_notify_timers.pop(topic, None))
            if not self._is_own_unlock():
                self._notify_unlock(user)

    def _is_own_unlock(self) -> bool:
        """ True within OWN_UNLOCK_WINDOW seconds after the app sent UNLOCK itself. The lock reports
            the new state and then who unlocked it in separate messages, so every notify path checks this.
        """
        return (
            self._own_unlock_at is not None
            and (self.ADapi.get_now() - self._own_unlock_at).total_seconds() <= OWN_UNLOCK_WINDOW
        )

    def _door_unlocked(self, topic:str) -> None:
        """ A door went from locked to unlocked. Ignores the unlock the app sent itself. """
        if self._is_own_unlock():
            return
        # Someone opened the door while the alarm is armed: give them a moment
        # before the sensors notify. A longer pause already running is kept.
        if not self._anyone_at_main_house_home():
            self._pause_alarm_notification(UNLOCK_ALARM_PAUSE)
        self._cancel_timer(self._unlock_notify_timers.get(topic))
        self._unlock_notify_timers[topic] = self.ADapi.run_in(
            self._unlock_wait_over, UNLOCK_USER_WAIT, topic = topic
        )

    def _unlock_wait_over(self, **kwargs) -> None:
        """ The lock did not report a new user in time: use what it has reported. """
        topic = kwargs.get('topic', '')
        self._unlock_notify_timers.pop(topic, None)
        door = self._door_state.get(topic)
        if door is None or door['locked'] or door['source'] == 'self' or self._is_own_unlock():
            return
        self._notify_unlock(door['user'])

    def _notify_unlock(self, unlock_user:Optional[str]) -> None:
        """ Notifies that the person with this lock_user unlocked the door, and a
            housekeeper unlocking in away mode starts wash mode.
        """
        if unlock_user is None:
            return
        for person in self.presence:
            if (
                person.lock_user is not None
                and str(unlock_user) == str(person.lock_user)
            ):
                if (
                    person.role == 'housekeeper'
                    and self.current_mode == translations.away
                ):
                    self._set_mode(translations.wash)
                self._notify(
                    message = f"{person.person_id} unlocked the door",
                    message_title = "Door unlock",
                    data = {'tag' : 'last_unlock_user'},
                    **self.door_unlock_delivery
                )
                break

    # ------------------------------------------------------------------
    # Vacation and presence
    # ------------------------------------------------------------------
    def _vacation_changed(self, entity, attribute, old, new, **kwargs) -> None:
        """ Vacation prevents vacuums from starting while away.
            When the switch is turned off while no adult is home the house is cleaned once
            before you get home, but only inside the normal vacuum start window.
            Kids at home do not block, same rule as when the last adult leaves (_away).
        """
        if new == 'on':
            self.vacation = True
        elif new == 'off':
            self.vacation = False
            if old in UNAVAILABLE_STATES:
                return # Home Assistant came back, not a real change
            if self._any_adult_home():
                return
            if not self._in_vacuum_window():
                self.ADapi.log(
                    f"{self.name}: Vacation ended outside the vacuum window "
                    f"{self.vacuum_earliest} to {self.vacuum_latest}. Vacuums not started.",
                    level = 'INFO'
                )
                return
            self.start_vacuum()

    def _outside_changed(self, entity, attribute, old, new, **kwargs) -> None:
        """ Listens for the manual outside switches. Only persons the tracker says are
            home are moved in or out of the presence count.
        """
        person = self._person_by_switch.get(entity)
        if person is None:
            return
        if new == 'on' and not person.outside_activated:
            person.update_is_outside(is_outside = True)
            if person.home:
                self._away(person)
        elif new == 'off' and person.outside_activated:
            person.update_is_outside(is_outside = False)
            if person.home:
                self._home(person)

    def _presence_changed(self, entity, attribute, old, new, **kwargs) -> None:
        """ Listens for trackers. unavailable and unknown are ignored, so a restart of
            Home Assistant or a tracker dropping out does not set away mode.
        """
        person = self._person_by_entity.get(entity)
        if person is None:
            return
        if new in UNAVAILABLE_STATES:
            self.ADapi.log(f"{self.name}: {entity} is {new}. Keeping last known presence.", level = 'DEBUG')
            return

        if new == 'home' and not person.home:
            person.update_state(is_home = True)
            if not person.outside_activated:
                self._home(person)
        elif new != 'home' and person.home:
            person.update_state(is_home = False)
            if not person.outside_activated:
                self._away(person)

    def _home(self, person:Person) -> None:
        """ A person is now home. The person state is updated by the caller. """
        if person.role in ADULT_ROLES:
            self.stop_vacuum()
        if person.role == 'tenant':
            return # No current logic

        if self._anyone_at_main_house_home():
            if self.current_mode == translations.away:
                self._set_mode(self._normal_mode())
                self.stop_alarm()
            # Family arrived with no adult home, or an adult arrived in family mode
            self._sync_family_mode()

            self._cancel_timer(self.away_handler)
            self.away_handler = None

            # Only the arriving adult or family member unlocks the door. A kid or a
            # housekeeper coming home does not, even when an adult is already home.
            # At night or away the door stays locked
            if (
                person.role in ADULT_ROLES
                and self.current_mode not in (translations.away, translations.night)
            ):
                self._set_auto_relock(False)

        elif person.role == 'housekeeper':
            # Nobody from the main house is home. The mode stays away (or wash after a
            # door unlock, see _mqtt_doorlock_event), only the alarm is silenced.
            # In wash mode the alarm is still armed from away, so stop it here too
            self._notify(
                message = f"Housekeeper {person.person_id} entered",
                message_title = "Housekeeping",
                also_if_not_home = True,
                only_when_away = True,
                data = {'tag' : 'last_unlock_user'}
            )
            if self.current_mode in (translations.away, translations.wash):
                self.stop_alarm()

    def _away(self, person:Person) -> None:
        """ A person left. The person state is updated by the caller.
            This is also the path back from wash mode: when the housekeeper leaves and
            somebody from the main house is home the mode goes back to normal. When
            nobody is home, the door locks and _set_away_mode starts the vacuums and
            sets away.
        """
        if person.role == 'tenant':
            return

        if (
            person.role == 'housekeeper'
            and self.current_mode == translations.wash
            and self._anyone_at_main_house_home()
        ):
            self._set_mode(self._normal_mode())

        # Morning ends when this person leaves and somebody from the main house stays.
        # No return: when only kids stay the door lock, away timer and vacuums below
        # must still run. _set_mode already set the right normal mode, so the
        # _sync_family_mode call below finds nothing to change
        if (
            person.stopMorning
            and self.current_mode == translations.morning
            and self._anyone_at_main_house_home()
        ):
            self._set_mode(self._normal_mode())

        # An adult left with family home, or the last family member left in family mode
        self._sync_family_mode()

        if self._any_adult_home():
            return # Someone is still home

        self._set_auto_relock(True)

        if self._outside_mode_blocks_away():
            return

        if self._kids_asleep_at_night():
            return

        # Kids may still be home: the door locks and the vacuums may start, but away
        # mode is only set if nobody is home (checked again in _set_away_mode after the delay)
        self._cancel_timer(self.away_handler)
        self.away_handler = self.ADapi.run_in(self._set_away_mode, self.delay_before_setting_away)

    def _set_away_mode(self, **kwargs) -> None:
        """ Starts the vacuums and sets away mode when no one is home.
            Timer callback from _away, after delay_before_setting_away.
        """
        self.away_handler = None
        if self._in_vacuum_window():
            self.start_vacuum()

        if not self._anyone_at_main_house_home():
            self.start_alarm()

            if self.current_mode != translations.away:
                self._set_mode(translations.away)

    # ------------------------------------------------------------------
    # Notification when nobody is home
    # ------------------------------------------------------------------
    def start_alarm(self) -> None:
        """ Starts listening for sensor activity.
            AppDaemon filters with the old/new callables, so the callback only runs for a
            real trigger. A sensor recovering from unavailable/unknown (old is None or one
            of UNAVAILABLE_STATES) is not a trigger (README, 0.3.1).
        """
        if not self.alarm_active:
            for sensor in self.alarmsensors:
                handle = self.ADapi.listen_state(self._sensor_activated, sensor,
                    old = lambda old: old not in UNAVAILABLE_STATES,
                    new = lambda new: new in ALARM_STATES,
                    namespace = self.HASS_namespace
                )
                self.sensor_handle.append(handle)
            self.alarm_active = True
            self.notify_on_alarm = True
            self.media_on_alarm = True

    def stop_alarm(self) -> None:
        """ Stops listening for sensor activity and clears the notification and media
            pauses, so the next start_alarm begins clean.
        """
        self._cancel_handles(self.sensor_handle)
        self.sensor_handle = []
        self.alarm_active = False
        self._cancel_timer(self._alarm_reset_timer)
        self._cancel_timer(self._media_reset_timer)
        self._alarm_reset_timer = None
        self._media_reset_timer = None
        self._alarm_pause_end = None
        self._media_pause_end = None
        self.notify_on_alarm = True
        self.media_on_alarm = True

    def _start_pause(self, handle, pause_end:Optional[datetime.datetime], callback, seconds:int):
        """ Re-arms a pause timer, unless the running one ends later than the new one.
            Returns the (handle, end time) to store.
        """
        new_end = self.ADapi.get_now() + datetime.timedelta(seconds = seconds)
        if (
            pause_end is not None
            and self._timer_active(handle)
            and pause_end > new_end
        ):
            return handle, pause_end # The running pause is longer, keep it
        self._cancel_timer(handle)
        return self.ADapi.run_in(callback, seconds), new_end

    def _pause_alarm_notification(self, seconds:int, notify:bool = True, media:bool = True) -> None:
        """ No notifications and/or alarm media until the pause is over.
            A pause that is already running and ends later is never shortened.
        """
        if notify:
            self.notify_on_alarm = False
            self._alarm_reset_timer, self._alarm_pause_end = self._start_pause(
                self._alarm_reset_timer, self._alarm_pause_end, self._reset_alarm_notification, seconds
            )
        if media:
            self.media_on_alarm = False
            self._media_reset_timer, self._media_pause_end = self._start_pause(
                self._media_reset_timer, self._media_pause_end, self._reset_alarm_media, seconds
            )

    def _sensor_activated(self, entity, attribute, old, new, **kwargs) -> None:
        """ Sends notification with picture if triggered, and plays music.
            Only called for a real trigger, see the old/new filters in start_alarm.
        """
        # Unlike _anyone_at_main_house_home, a housekeeper at home also silences the
        # alarm: they work inside the main house. Tenants live separately and do not
        for person in self.presence:
            if person.role != 'tenant' and person.is_home():
                return

        send_notification = self.notify_on_alarm
        play_media = (
            self.media_on_alarm
            and bool(self.alarm_media)
            and entity not in self.alarm_no_media
        )
        if not send_notification and not play_media:
            return
        self._pause_alarm_notification(ALARM_NOTIFICATION_PAUSE, notify = send_notification, media = play_media)

        if send_notification:
            self._alarm_notification(entity)
        if play_media:
            self._alarm_media()

    def _alarm_notification(self, entity:str) -> None:
        """ Notification with a picture if the sensor has a camera. """
        data:Dict[str, Any] = {'tag' : 'sensor_activated_in_modeManagement'}
        context:Dict[str, Any] = {'sensor': entity} # For the agent
        camera = self.alarm_cameras.get(entity, None)
        delay = 0
        if camera:
            context['camera'] = camera
            if self._save_image is not None:
                path = self._save_image(
                    ADapi = self.ADapi,
                    target_directory = self.snapshot_directory,
                    local_directory = '',
                    camera_entity = camera,
                    namespace = self.HASS_namespace,
                    keep_days = self.snapshot_keep_days,
                )
                context['snapshot'] = path
                data['image'] = path                # Android
                data['attachment'] = {'url': path}  # iOS
                delay = SNAPSHOT_WRITE_DELAY
            else:
                data['image'] = f"/api/camera_proxy/{camera}"       # Android
                data['entity_id'] = camera                          # iOS
                data['push'] = {'category': 'camera'}               # iOS

        if delay:
            self.ADapi.run_in(self._send_alarm_notification, delay, entity = entity, data = data, context = context)
        else:
            self._send_alarm_notification(entity = entity, data = data, context = context)

    def _alarm_media(self) -> None:
        """ Selects source, sets volume and starts the alarm playlists. """
        for play_media in self.alarm_media:
            # AlarmMedia guarantees amp is set when source, volume or normal_volume is
            if play_media.source is not None:
                self.ADapi.call_service('media_player/select_source',
                    entity_id = play_media.amp,
                    source = play_media.source,
                    namespace = self.HASS_namespace
                )
            if play_media.volume is not None:
                self.ADapi.call_service('media_player/volume_set',
                    entity_id = play_media.amp,
                    volume_level = play_media.volume,
                    namespace = self.HASS_namespace
                )
            self.ADapi.run_in(self._play_alarm_on_speakers, MEDIA_START_DELAY,
                play_media = play_media
            )

    def _send_alarm_notification(self, **kwargs) -> None:
        """ Sends the sensor notification, then asks the agent if it is critical.
            Called directly or from run_in when a snapshot is written.
        """
        notification = {
            'message': f"{kwargs['entity']}",
            'message_title': "Sensor triggered",
            'also_if_not_home': True,
            'only_when_away': True,
            'data': kwargs['data'],
        }
        self._notify(**notification)
        self._ask_agent(kind = 'sensor_triggered', context = kwargs['context'], notification = notification)

    def _play_alarm_on_speakers(self, **kwargs) -> None:
        """ Plays media after sensor is triggered. """
        play_media:AlarmMedia = kwargs['play_media']
        self.ADapi.call_service('media_player/play_media',
            entity_id = play_media.player,
            media_content_id = play_media.playlist,
            media_content_type = 'music',
            namespace = self.HASS_namespace
        )
        if play_media.normal_volume is not None:
            self.ADapi.run_in(self._reset_soundlevel, VOLUME_RESET_DELAY,
                play_media = play_media
            )

    def _reset_soundlevel(self, **kwargs) -> None:
        """ Sets sound level back to normal volume after alarm. """
        play_media:AlarmMedia = kwargs['play_media']
        self.ADapi.call_service('media_player/volume_set',
            entity_id = play_media.amp,
            volume_level = play_media.normal_volume,
            namespace = self.HASS_namespace
        )

    def _reset_alarm_notification(self, **kwargs) -> None:
        """ Resets timer so that any sensors triggered it will send a new notification. """
        self.notify_on_alarm = True

    def _reset_alarm_media(self, **kwargs) -> None:
        """ Allows alarm media to play again. """
        self.media_on_alarm = True

    # ------------------------------------------------------------------
    # Vacuum
    # ------------------------------------------------------------------
    def start_vacuum(self) -> None:
        """ Embedded control first, then the event for a stand-alone VacuumManager. """
        if self.vacuum_control is not None:
            self.vacuum_control.start()
        if self.vacuum_event:
            self.ADapi.fire_event(self.vacuum_event, action = 'start', namespace = self.HASS_namespace)

    def stop_vacuum(self) -> None:
        """ Sends the vacuums back: embedded control first, then the event. """
        if self.vacuum_control is not None:
            self.vacuum_control.stop()
        if self.vacuum_event:
            self.ADapi.fire_event(self.vacuum_event, action = 'stop', namespace = self.HASS_namespace)
