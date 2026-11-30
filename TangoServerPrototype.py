#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Prototype for Python based tango device server
A. L. Sanin, started 05.07.2021
"""
import os
import sys
import threading
from functools import wraps

if os.path.realpath('../TangoUtils') not in sys.path: sys.path.append(os.path.realpath('../TangoUtils'))

import collections
import io
import logging
import time
from multiprocessing import Lock
from threading import RLock

import numpy
import tango
from tango import AttrWriteType, DispLevel, DevState
from tango.server import Device, attribute, command
import webbrowser

from ThreadSafeDict import ThreadSafeDict
from Configuration import Configuration
from TangoUtils import TangoLogHandler, TANGO_LOG_LEVELS, TangoDeviceProperties
from config_logger import config_logger, LOG_FORMAT_STRING
from log_exception import log_exception

APPLICATION_NAME = 'Python Prototype Tango Server'
APPLICATION_NAME_SHORT = 'Python Prototype Tango Server'
APPLICATION_VERSION = '6.0'     # from 3.0 save config to properties removed (unsafe)
                                # from 4.0 TangoServerPrototype.devices is dictionary
                                # from 6.0 TangoServerPrototype.devices is ThreadSafeDict
                                #   file_modified time excluded from attributes
                                #   because it varies at different locations of repository
LOG_LIST_LENGTH = 500

FMT = os.path.getmtime(__file__)
FMTS = time.strftime("%d-%m-%Y-%H:%M:%S", time.gmtime(os.path.getmtime(__file__)))


import threading
import weakref
from functools import wraps


import inspect
import threading
import weakref
from functools import wraps

def safe_call(func=None, *, default=None):
    """
    Перехватывает все исключения (кроме KeyboardInterrupt и SystemExit).
    Можно использовать как @safe_call или @safe_call(default=...).
    """
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            try:
                return f(*args, **kwargs)
            except Exception:
                log_exception("Ошибка при выполнении %s", f.__qualname__)
                return default
        return wrapper

    if func is not None:
        return decorator(func)
    return decorator

def is_target_method(attr_name: str, attr_value) -> bool:
    if attr_name.startswith("__"):
        return False

    # 1. Проверка по префиксу имени (добавьте 'init_device', если его тоже нужно блокировать)
    if attr_name.startswith(("read_", "write_", "delete_device")) or attr_name == "init_device":
        return inspect.isfunction(attr_value)

    # 2. Проверка наличия декоратора @command
    # В PyTango @command добавляет служебные атрибуты на функцию (например, __tango_command__ или fget)
    if inspect.isfunction(attr_value):
        has_command_attr = any(
            "command" in key.lower() for key in getattr(attr_value, "__dict__", {})
        )
        if has_command_attr:
            return True

    return False


def thread_safe_per_instance(cls):
    locks: dict[int, threading.RLock] = {}
    guard = threading.Lock()

    def get_lock(instance) -> threading.RLock:
        obj_id = id(instance)
        lock = locks.get(obj_id, None)
        if lock is None:
            with guard:
                lock = locks.get(obj_id, None)
                if lock is None:
                    lock = threading.RLock()
                    locks[obj_id] = lock
                    try:
                        weakref.finalize(instance, locks.pop, obj_id, None)
                    except TypeError:
                        pass
        return lock

    for attr_name, attr_value in cls.__dict__.items():
        if inspect.isfunction(attr_value) and not attr_name.startswith("__"):
            @wraps(attr_value)
            def locked_method(self, *args, _func=attr_value, **kwargs):
                with get_lock(self):
                    return _func(self, *args, **kwargs)

            setattr(cls, attr_name, locked_method)

    return cls
class TangoServerPrototype(Device):
    # ******** class variables ***********
    server_version_value = APPLICATION_VERSION + ' ' + FMTS
    server_name_value = APPLICATION_NAME_SHORT
    devices = ThreadSafeDict()
    POLLING_ENABLE_DELAY = 0.2
    DO_NOT_USE_PROPERTIES = ('polled_attr', '_polled_attr')

    # ******** attributes ***********
    # file_modified_time = attribute(label="file_modified_time", dtype=str,
    #                            display_level=DispLevel.EXPERT,
    #                            access=AttrWriteType.READ,
    #                            unit="", format="%s",
    #                            doc="Python source file modification time")

    server_version = attribute(label="server_version", dtype=str,
                               display_level=DispLevel.OPERATOR,
                               access=AttrWriteType.READ,
                               unit="", format="%s",
                               doc="Server version")

    server_name = attribute(label="server_name", dtype=str,
                            display_level=DispLevel.OPERATOR,
                            access=AttrWriteType.READ,
                            unit="", format="%s",
                            doc="Server name")

    log_level = attribute(label="log_level", dtype=str,
                          display_level=DispLevel.EXPERT,
                          access=AttrWriteType.READ_WRITE,
                          unit="", format="%7s",
                          doc="Server log level")

    log_messages = attribute(label="log_messages", dtype=[str],
                             access=AttrWriteType.READ,
                             display_level = DispLevel.EXPERT,
                             # unit="", format="%s",
                             max_dim_x=LOG_LIST_LENGTH,
                             max_dim_y=0,
                             doc="Last logger messages")

    # ******** init_device ***********
    def init_device(self):
        super().init_device()
        self.name = self.get_name()
        # prefix for logs
        self.pre = f'{self.name} Server Prototype'
        self.set_state(DevState.INIT, 'Initialization')
        # default logger
        self.logger = config_logger(level=logging.INFO)
        # logging to deque
        self.ip = ''
        self.dlh = None
        self.configure_deque_logging(LOG_LIST_LENGTH)
        # default configuration
        self.config = Configuration()
        # config from file
        self.read_config_from_file()
        # config from properties
        self.properties = TangoDeviceProperties(self.name)
        self.read_config_from_properties()
        # dictionary for created attributes
        self.dynamic_attributes = ThreadSafeDict({})
        if not hasattr(self, 'init_count'):
            self.init_count = -1
        self.init_count += 1
        # set log level
        level = self.config.get('log_level', logging.INFO)
        self.logger.setLevel(level)
        self.log_debug('Log level has been set to %s', logging.getLevelName(self.logger.getEffectiveLevel()))
        self.log_level.set_write_value(logging.getLevelName(self.logger.getEffectiveLevel()))
        # register device
        TangoServerPrototype.devices[self.name] = self
        # set final state
        self.set_state(DevState.RUNNING, 'Initialization finished')
        # call set_config, which should be determined for descendants
        self.set_config()
        self.initialize_dynamic_attributes()

    def delete_device(self):
        TangoServerPrototype.devices.pop(self.name, None)
        if hasattr(self, 'init_po'):
            self.save_polling_state()
            # self.stop_polling()
            self.init_po = True
        if hasattr(self, 'init_da'):
            self.remove_dynamic_attributes()
            self.init_da = True
        super().delete_device()

    def set_config(self) -> bool:
        return True

    # region ******** attribute r/w procedures ***********
    # def read_file_modified_time(self):
    #     return FMTS

    def read_server_version(self):
        return self.server_version_value

    def read_server_name(self):
        return self.server_name_value

    def read_log_level(self):
        return logging.getLevelName(self.logger.getEffectiveLevel())

    def write_log_level(self, value):
        try:
            try:
                v = int(value)
            except KeyboardInterrupt:
                raise
            except:
                v = value.upper()
            self.logger.setLevel(v)
            # configure tango logging
            # self.set_tango_log_level(value)
            self.set_running()
        except KeyboardInterrupt:
            raise
        except:
            msg = f'{self.pre} Can not set Log level to {value}'
            self.log_exception(msg)
            self.set_fault(msg)

    def set_tango_log_level(self, level=None):
        try:
            util = tango.Util.instance(self)
            dserver = util.get_dserver_device()
            dserver_name = dserver.get_name()
            dserver_proxy = tango.DeviceProxy(dserver_name)
            if level is None:
                level = TANGO_LOG_LEVELS[self.read_log_level()]
            elif isinstance(level, str):
                level = TANGO_LOG_LEVELS[level.upper()]
            # 5 - DEBUG; 4 - INFO; 3 - WARNING; 2 - ERROR; 1 - FATAL; 0 - OFF
            dserver_proxy.command_inout('SetLoggingLevel', [[level], [self.get_name()]])
        except KeyboardInterrupt:
            raise
        except:
            msg = f'Can not set Tango log level to {level}'
            self.log_exception(msg)
            self.set_fault(msg)

    def read_log_messages(self, attr=None):
        v = ['']
        if hasattr(self, 'dlh') and self.dlh:
            # return self.dlh.get_value()
            v = self.dlh.get_value()
        if attr is not None:
            attr.set_value(v)
        return v
    # endregion ******** attribute r/w procedures ***********

    # region ******** commands ***********
    @command(dtype_in=int)
    def set_log_level(self, level):
        self.write_log_level(level)
        msg = 'Log level has been set to %s' % self.read_log_level()
        self.log_debug(msg)

    @command(dtype_in=None, dtype_out=bool)
    def open_url(self):
        url = ''
        if 'url' in self.properties:
            url = self.properties.get('url')[0]
        else:
            if 'ip' in self.properties:
                url = self.properties.get('ip')[0]
            else:
                self.log_debug('URL can not be determined')
                return False
        self.log_debug('URL =%s', url)
        try:
            webbrowser.open_new_tab(url)
        except:
            self.log_error('Error opening %s', url)
            return False
        return True
    # endregion ******** commands ***********

    # ******** additional helper functions ***********
    def save_polling_state(self, target_property='_polled_attr'):
        self.save_da_polling()
        self.config[target_property] = []
        pv = self.properties.get('polled_attr', [])
        result = []
        i = 0
        while i < len(pv)-1:
            try:
                v = int(pv[i + 1])
                result.append(pv[i])
                result.append(pv[i + 1])
                i += 1
            except KeyboardInterrupt:
                raise
            except:
                self.log_exception(f'Wrong format for polled_attr {pv[i]}')
            i += 1
        if result:
            # write to device properties
            self.properties[target_property] = result
            self.log_debug(f'Polling state {result} saved to {target_property}')
            self.init_po = True
            return True
        else:
            if pv:
                self.log_info(f'Wrong format for polled_attr {pv}, save ignored')
                self.init_po = False
            else:
                del self.properties[target_property]
                # self.log_debug(f'Polling for {dev_name} can not be set, {target_property} deleted')
                self.init_po = False
            return False

    def save_da_polling(self):
        # self.logger.debug('entry')
        polled = self.properties.get('polled_attr', [])
        # self.logger.debug('mark')
        for name in self.dynamic_attributes:
            try:
                i = polled.index(name)
                value = int(polled[i+1])
                self.set_attribute_property(name, 'polling', str(value))
                self.log_debug(f'Polling state {value} saved for {name}')
            except KeyboardInterrupt:
                raise
            except ValueError:
                pass
            except:
                self.log_exception(f'Error saving polling for {name}')

    def save_attribute_property(self, attr: str, prop: str):
        try:
            _prop = '_' + prop
            value = self.set_attribute_property(attr, prop)
            self.set_attribute_property(attr, _prop, str(value))
            self.log_debug(f'Property {prop} for {attr} saved to {_prop}')
        except KeyboardInterrupt:
            raise
        except:
            self.log_exception(f'Error saving {prop} for {attr}')

    def get_saved_polling_period(self, attr_name, prop_name='_polled_attr'):
        try:
            pa = self.properties.get(prop_name)
            i = pa.index(attr_name)
            if i < 0:
                return -1
            return int(pa[i + 1])
        except KeyboardInterrupt:
            raise
        except:
            return -1

    def restore_polling(self, attr_name=None, prop_name='_polled_attr'):
        if not (hasattr(self, 'init_po') and self.init_po):
            return
        restored_with_errors = []
        restored = []
        try:
            dp = tango.DeviceProxy(self.get_name())
            name_value_list = self.properties.get(prop_name, [])
            for name in self.dynamic_attributes:
                if attr_name is None or attr_name == name:
                    try:
                        i = name_value_list.index(name)
                        value = int(name_value_list[i + 1])
                        if value > 0:
                            # self.poll_attribute(name, value)
                            dp.poll_attribute(name, value)
                            # workaround to prevent tango feature
                            time.sleep(self.POLLING_ENABLE_DELAY)
                            restored.append(name)
                            self.log_debug(f'Polling {value} for {name} has been restored')
                        else:
                            restored_with_errors.append(name)
                    except KeyboardInterrupt:
                        raise
                    except ValueError:
                        continue
                    except:
                        log_exception()
                        restored_with_errors.append(name)
                        continue
            if restored_with_errors:
                self.log_info(f'Polling can not be restored for {restored_with_errors}')
        except KeyboardInterrupt:
            raise
        except:
            self.log_exception('Polling restore exception')
            return
        if attr_name is None:
            # self.delete_device_property(prop_name)
            self.init_po = False

# new format for polling property at the attribute
        for name in self.dynamic_attributes:
            if name in restored:
                continue
            try:
                value = int(self.get_attribute_property(name, 'polling'))
                if value > 0:
                    dp.poll_attribute(name, value)
                    # workaround to prevent tango feature
                    time.sleep(self.POLLING_ENABLE_DELAY)
                    restored.append(name)
                    self.log_debug(f'Polling {value} for {name} has been restored')
                else:
                    restored_with_errors.append(name)
            except KeyboardInterrupt:
                raise
            except ValueError:
                continue
            except KeyError:
                continue
            except:
                self.log_exception('Polling restore exception')
                restored_with_errors.append(name)
                continue
        if restored_with_errors:
            self.log_info(f'Polling can not be restored for {restored_with_errors}')

    def log_exception(self, message='', *args, level=logging.ERROR, **kwargs):
        if hasattr(self, 'pre'):
            msg = f'{self.pre} {message}'
        else:
            msg = f'{self.get_name()} {message}'
        kwargs['stacklevel'] = kwargs.pop('stacklevel', 2) + 1
        log_exception(self.logger, msg, *args, level=level, **kwargs)

    def _log(self, level, message='', *args, **kwargs):
        if hasattr(self, 'pre'):
            message = f'{self.pre} {message}'
        else:
            message = f'{self.get_name()} {message}'
        sl = kwargs.pop('stacklevel', 1)
        if sys.version_info.major >= 3 and sys.version_info.minor >= 8:
            kwargs['stacklevel'] = sl + 2
        self.logger.log(level, message, extra={"self_id": id(self)}, *args, **kwargs)

    def log_debug(self, message='', *args, **kwargs):
        self._log(logging.DEBUG, message, *args, **kwargs)

    def debug(self, *args, **kwargs):
        kwargs['stacklevel'] = 2
        self.log_debug(*args, **kwargs)

    def log_info(self, message='', *args, **kwargs):
        self._log(logging.INFO, message, *args, **kwargs)

    def info(self, *args, **kwargs):
        kwargs['stacklevel'] = 2
        self.log_info(*args, **kwargs)

    def log_warning(self, message='', *args, **kwargs):
        self._log(logging.WARNING, message, *args, **kwargs)

    def warning(self, *args, **kwargs):
        kwargs['stacklevel'] = 2
        self.log_warning(*args, **kwargs)

    def log_error(self, message='', *args, **kwargs):
        self._log(logging.ERROR, message, *args, **kwargs)

    def error(self, *args, **kwargs):
        kwargs['stacklevel'] = 2
        self.log_error(*args, **kwargs)

    def set_write_attribute_defaults(self):
        try:
            attribute_list = self.attribute_list_query_ex()
            # for attribute in attribute_list:
            #     if attribute.writable == AttrWriteType.WRITE or attribute.writable == AttrWriteType.READ_WRITE:
            #         name = attribute.name
            #         attr = self.get_attribute_by_name('ampli')
            # attr_obj = self.get_device_attr().get_attr_by_name(name)
            # attr_obj = self.get_device_attr().get_w_attr_by_name(name)
            # value = getattr(self, name)
            # attr_obj.set_write_value(value)
            # print(f'Set Writing {name} {value}')
        except:
           self.log_exception('Exception raised while setting write attributes')


    def get_device_property(self, prop: str, default=None):
        try:
            db = tango.Database()
            pr = db.get_device_property(self.get_name(), prop)[prop]
            # pr = self.device_proxy.get_property(prop)[prop]
            result = None
            if len(pr) > 0:
                result = pr[0]
            if default is None:
                return result
            if result is None or result == '':
                return default
            else:
                return type(default)(result)
        except KeyboardInterrupt:
            raise
        except:
            return default

    def set_device_property(self, prop: str, value: str):
        prop = str(prop)
        try:
            db = tango.Database()
            # self.device_proxy.put_property({prop: value})
            db.put_device_property(self.get_name(), {prop: [value]})
        except KeyboardInterrupt:
            raise
        except:
            self.log_exception(f'Error writing property {prop}')

    def delete_device_property(self, prop: str):
        prop = str(prop)
        try:
            db = tango.Database()
            db.delete_device_property(self.get_name(), prop)
        except KeyboardInterrupt:
            raise
        except:
            self.log_exception(f'Error deleting property {prop}')

    def get_attribute_property(self, attr_name: str, prop_name:str = None):
        db = tango.Database()
        # db = self.device_proxy.get_device_db()
        apr = db.get_device_attribute_property(self.get_name(), attr_name)
        if prop_name is None:
            return apr[attr_name]
        return apr[attr_name][prop_name][0]

    def set_attribute_property(self, attr_name, prop_name, value):
        db = tango.Database()
        # db = self.device_proxy.get_device_db()
        apr = db.get_device_attribute_property(self.get_name(), attr_name)
        apr[attr_name][prop_name] = str(value)
        db.put_device_attribute_property(self.get_name(), apr)

    def initialize_dynamic_attributes(self, *args, **kwargs):
        # For device dynamic attribute initialization override this method
        # and use post_init_callback() method to create device-specific attributes.
        pass

    def remove_dynamic_attributes(self, *args, **kwargs):
        return

    def read_config_from_properties(self, default=None):
        props = self.properties.to_dict()
        if not hasattr(self, 'config'):
            self.config = Configuration(default=default)
        for p in props:
            if p in self.config:
                self.config[p] = type(self.config[p])(props[p][0])
            else:
                self.config[p] = props[p][0]
        # remove properties internally used by tango system
        for attr_name in TangoServerPrototype.DO_NOT_USE_PROPERTIES:
            self.config.pop(attr_name, None)

    def write_config_to_properties(self):
        for p in self.config:
            if p not in TangoServerPrototype.DO_NOT_USE_PROPERTIES:
                self.properties[p] = self.config[p]
        # self.device_proxy.put_property(self.config.data)

    def read_config_from_file(self, file_name=None):
        if file_name is None:
            file_name = self.__class__.__name__ + '.json'
        if not hasattr(self, 'config'):
            self.config = Configuration(file_name)
        else:
            self.config.read(file_name)

    def configure_deque_logging(self, maxlen=100):
        # if hasattr(self.logger, 'tango_dlh'):
        #     self.dlh = self.logger.tango_dlh
        #     return
        self.dlh = DequeLogHandler(maxlen)
        self.logger.addHandler(self.dlh)
        # filter messages for given device only
        self.dlh.addFilter(IdFilter(id(self)))
        # self.logger.tango_dlh = self.dlh

    def configure_tango_logging(self):
        # add logging to TLS
        tlh = TangoLogHandler(self)
        self.logger.addHandler(tlh)
        self.start_logging()
        # self.logger.error('***** %s', self.get_logger())
        # a=self.get_logger().__dir__()
        # self.logger.error('***** %s', self.tango_logging)
        # set logging level via dserver !!! Working only after server start, not during init !!!
        # util = tango.Util.instance()
        # dserver = util.get_dserver_device()
        # 5 - DEBUG; 4 - INFO; 3 - WARNING; 2 - ERROR; 1 - FATAL; 0 - OFF
        # level = TANGO_LOG_LEVELS[self.logger.getEffectiveLevel()]
        # dserver.command_inout('SetLoggingLevel',[[level],[self.get_name()]])
        #
        # set device logging properties - has no effect
        # self.set_device_property('logging_level', self.logger.getEffectiveLevel())
        # self.set_device_property('logging_level', "5")
        # self.set_device_property('logging_target', 'console')
        # self.init_logger() # has no effect
        # self.start_logging() # has no effect
        # self.tango_logging = True

    def set_running(self, msg='I/O OK'):
        # self.log_debug(msg, stacklevel=2)
        self.set_state(DevState.RUNNING)
        self.set_status(msg)

    def set_fault(self, msg='Error during I/O'):
        self.logger.error(msg, stacklevel=2)
        self.set_state(DevState.FAULT)
        self.set_status(msg)

    def set_state(self, state, msg=None):
        super().set_state(state)
        if msg is not None:
            self.set_status(msg)

    def set_status(self, msg):
        if not msg.startswith(self.pre):
            msg = f'{self.pre} {msg}'
        super().set_status(msg)


def correct_polled_attr_for_server(server_name=None):
    d_b = tango.Database()
    if not server_name:
        server_name = os.path.basename(sys.argv[0]).replace('.py', '')
        # server_name = os.path.basename(__file__).replace('.py', '')
    pr_n = 'polled_attr'
    dev_cl = d_b.get_device_class_list(server_name + '/' + sys.argv[1])
    vst = dev_cl.value_string
    i = 0
    for st in vst:
        if st == server_name:
            dev_n = vst[i - 1]
            # d_b.delete_device_property(dev_n, pr_n)
            pr_v = d_b.get_device_property(dev_n, pr_n)[pr_n]
            result = []
            for j in range(len(pr_v)):
                try:
                    val = int(pr_v[j + 1])
                    result.append(pr_v[j])
                    result.append(pr_v[j + 1])
                    j += 1
                except KeyboardInterrupt:
                    raise
                except:
                    # print('Wrong syntax for', pr_v[j], dev_n)
                    pass
            # print('Corrected syntax for', dev_n, result)
            d_b.put_device_property(dev_n, {pr_n: result})


def delete_property_for_server(property_name, server_name=None):
    db = tango.Database()
    if server_name is None:
        # get server name from command line
        server_name = os.path.basename(sys.argv[0]).replace('.py', '')
    dev_class_list = db.get_device_class_list(server_name + '/' + sys.argv[1]).value_string
    i = 0
    for st in dev_class_list:
        if st == server_name:
            # next is device name
            device_name = st[i - 1]
            db.delete_device_property(device_name, property_name)
        # skip line with device name
        i += 1


def looping():
    # for dev in TangoServerPrototype.devices:
    #     pass
    print('Empty loop. Overwrite or disable.')
    time.sleep(1.0)
    pass


def post_init_callback():
    # Default post init callback.
    # Adds device specific dynamic attributes and restores polling for them.
    # Called once after all created devices initialization at server startup.
    for dev in TangoServerPrototype.devices:
        v = TangoServerPrototype.devices[dev]
        v.initialize_dynamic_attributes()
    for dev in TangoServerPrototype.devices:
        v = TangoServerPrototype.devices[dev]
        v.restore_polling()

class IdFilter(logging.Filter):
    def __init__(self, self_id: int):
        super().__init__()
        self.self_id = self_id

    def filter(self, record: logging.LogRecord) -> bool:
        # 1. Проверяем, передан ли user_id через параметр extra
        self_id = getattr(record, "self_id", None)
        result = self_id is None or self_id == self.self_id
        return result


class DequeLogHandler(logging.Handler):
    def __init__(self, maxlen=100, level=logging.DEBUG, formatter=None):
        super().__init__(level)
        self.deque = collections.deque(maxlen=maxlen)
        self._lock = RLock()
        self.ip = None
        with self._lock:
            if formatter is None:
                try:
                    self.setFormatter(config_logger.log_formatter)
                except KeyboardInterrupt:
                    raise
                except:
                    try:
                        log_formatter = logging.Formatter(LOG_FORMAT_STRING, datefmt='%H:%M:%S')
                        self.setFormatter(log_formatter)
                    except KeyboardInterrupt:
                        raise
                    except:
                        print('ERROR: Formatter is not defined')
            else:
                self.setFormatter(formatter)
        self.setLevel(level)

    def emit(self, record):
        log_entry = self.format(record)
        with self._lock:
            self.deque.append(log_entry)

    def get_value(self):
        with self._lock:
            return list(self.deque)

if __name__ == "__main__":
    print('Do not run TangoServerPrototype device directly')
    # TangoServerPrototype.run_server(post_init_callback=post_init_callback)
    # TangoServerPrototype.run_server(post_init_callback=post_init_callback, event_loop=looping)
    # TangoServerPrototype.run_server(event_loop=looping)
    # TangoServerPrototype.run_server()
