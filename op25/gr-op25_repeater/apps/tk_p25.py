# P25 trunking module
#
# Copyright 2020-2026 Graham J. Norbury - gnorbury@bondcar.com
# 
# This file is part of OP25
# 
# OP25 is free software; you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3, or (at your option)
# any later version.
# 
# OP25 is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY
# or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public
# License for more details.
# 
# You should have received a copy of the GNU General Public License
# along with OP25; see the file COPYING. If not, write to the Free
# Software Foundation, Inc., 51 Franklin Street, Boston, MA
# 02110-1301, USA.
#

import sys
import collections
import ctypes
import time
import json
import codecs
import ast
from collections import deque
from helper_funcs import *
from log_ts import log_ts
from gnuradio import gr
import gnuradio.op25_repeater as op25_repeater

#################

CC_TIMEOUT_RETRIES = 3   # Number of control channel framing timeouts before hunting
VC_TIMEOUT_RETRIES = 3   # Number of voice channel framing timeouts before expiry
TGID_DEFAULT_PRIO = 3    # Default tgid priority when unassigned
TGID_HOLD_TIME = 2.0     # Number of seconds to give previously active tgid exclusive channel access
TGID_SKIP_TIME = 4.0     # Number of seconds to blacklist a previously skipped tgid
TGID_EXPIRY_TIME = 1.0   # Number of seconds to allow tgid to remain active with no updates received
FREQ_EXPIRY_TIME = 1.2   # Number of seconds to allow freq to remain active with no updates received
STRM_EXPIRY_TIME = 5.0   # Number of seconds to allow stream to remain active with no updates received
EXPIRY_TIMER = 0.2       # Number of seconds between checks for tgid/freq expiry
PATCH_EXPIRY_TIME = 20.0 # Number of seconds until patch expiry
WUID_EXPIRY_TIME = 14400 # Number of seconds until WUID registration expiry (4hrs, per TIA-102.AABD)
CLEANUP_TIMER = 0.5      # Number of seconds between cleanup intervals
CALL_LOG_MAX_LEN = 10    # Maximum number of call_log entries to retain

#################
# Helper functions specific to tk_p25

def meta_update(meta_q, tgid = None, tag = None, rid = None, rtag = None, str_id = 0, ts = time.time(), debug = 0):
    if meta_q is None:
        return
    d = {'json_type': 'meta_update'}
    d['tgid'] = tgid
    d['tag'] = tag
    d['rid'] = rid
    d['rtag'] = rtag
    msg = gr.message().make_from_string(json.dumps(d), -2, ts, 0)
    if not meta_q.full_p():
        meta_q.insert_tail(msg)
        if debug > 10:
            sys.stderr.write("%s [S%d] meta_update: queued[%d] msg: %s\n" % (log_ts.get(), str_id, meta_q.count(), json.dumps(d)))
    else:
        if debug > 10:
            sys.stderr.write("%s [S%d] meta_update: dropped[%d] msg: %s\n" % (log_ts.get(), str_id, meta_q.count(), json.dumps(d)))

def add_default_tgid(tgs, tgid):
    if tgs is None:
        return
    if tgid not in tgs:
        tgs[tgid] = {'counter':0}
        tgs[tgid]['tgid'] = tgid
        tgs[tgid]['prio'] = TGID_DEFAULT_PRIO
        tgs[tgid]['tag'] = ""
        tgs[tgid]['srcaddr'] = 0
        tgs[tgid]['time'] = 0
        tgs[tgid]['rfss_site_info'] = {}
        tgs[tgid]['encrypted'] = 0
        tgs[tgid]['svcopts'] = 0x04
        tgs[tgid]['algid'] = -1
        tgs[tgid]['keyid'] = -1
        tgs[tgid]['receiver'] = None
        tgs[tgid]['sites'] = []

def add_default_rid(srcids, rid):
    if srcids is None:
        return
    if rid not in srcids:
        srcids[rid] = {'counter':0}
        srcids[rid]['rid'] = rid
        srcids[rid]['tag'] = ""
        srcids[rid]['time'] = 0
        srcids[rid]['tgs'] = {}

def read_tags_file(tags_file, tgs, log_header = "", debug = 0):
    import csv
    try:
        with open(tags_file, 'r') as csvfile:
            sreader = csv.reader(decomment(csvfile), delimiter='\t', quotechar='"', quoting=csv.QUOTE_ALL)
            for row in sreader:
                if len(row) < 2:
                    continue
                try:
                    if ord(row[0][0]) == 0xfeff:
                        row[0] = row[0][1:] # remove UTF8_BOM (Python2 version)
                    if ord(row[0][0]) == 0xef and ord(row[0][1]) == 0xbb and ord(row[0][2]) == 0xbf:
                        row[0] = row[0][3:] # remove UTF8_BOM (Python3 version)
                    tgid = int(row[0])
                    tag = utf_ascii(row[1])
                except (IndexError, ValueError) as ex:
                    sys.stderr.write("read_tags_file: exception %s\n" % ex)
                    continue
                if len(row) >= 3:
                    try:
                        prio = int(row[2])
                    except ValueError as ex:
                        prio = TGID_DEFAULT_PRIO
                else:
                    prio = TGID_DEFAULT_PRIO

                if tgid not in tgs:
                    add_default_tgid(tgs, tgid)
                tgs[tgid]['tag'] = tag
                tgs[tgid]['prio'] = prio
                if debug > 1:
                    sys.stderr.write("%s setting tgid(%d), prio(%d), tag(%s)\n" % (log_header, tgid, prio, tag))
    except (IOError) as ex:
        sys.stderr.write("read_tags_file: exception %s\n" % ex)

def read_rids_file(tags_file, rids, log_header = "", debug = 0):
    import csv
    try:
        with open(tags_file, 'r') as csvfile:
            sreader = csv.reader(decomment(csvfile), delimiter='\t', quotechar='"', quoting=csv.QUOTE_ALL)
            for row in sreader:
                if len(row) < 2:
                    continue
                try:
                    if ord(row[0][0]) == 0xfeff:
                        row[0] = row[0][1:] # remove UTF8_BOM (Python2 version)
                    if ord(row[0][0]) == 0xef and ord(row[0][1]) == 0xbb and ord(row[0][2]) == 0xbf:
                        row[0] = row[0][3:] # remove UTF8_BOM (Python3 version)
                    rid = int(row[0])
                    tag = utf_ascii(row[1])
                except (IndexError, ValueError) as ex:
                    sys.stderr.write("read_rid_file: exception %s\n" % ex)
                    sys.stderr.write("row: %s\n" % row)
                    continue

                if rid not in rids:
                    add_default_rid(rids, rid)
                rids[rid]['tag'] = tag
                if debug > 1:
                    sys.stderr.write("%s setting rid(%d), tag(%s)\n" % (log_header, rid, tag))
    except (IOError) as ex:
        sys.stderr.write("read_rid_file: exception %s\n" % ex)

def get_slot(slot):
    if slot is not None:
        return str(slot)
    else:
        return "-"

def get_tgid(tgid):
    if tgid is not None:
        return str(tgid)
    else:
        return ""

#################
# Main trunking class
class rx_ctl(object):
    def __init__(self, debug=0, frequency_set=None, nbfm_ctrl=None, fa_ctrl=None, config={}, meta_streams = {}):
        self.frequency_set = frequency_set
        self.nbfm_ctrl = nbfm_ctrl
        self.fa_ctrl = fa_ctrl
        self.debug = debug
        self.receivers = {}
        self.sites = {}
        self.systems = {}
        self.streams = {}
        self.systems_mutex = TimeoutLock(timeout=1.0)
        self.cleanup_timer = time.time()
        self.call_log = deque(maxlen=CALL_LOG_MAX_LEN)
        self.call_log_mutex = TimeoutLock(timeout=1.0)

        if 'systems' in config:
            for syst in config['systems']:
                syst_wacn  = ast.literal_eval(from_dict(syst, "wacn", "0"))
                syst_sysid = ast.literal_eval(from_dict(syst, "sysid", "0"))
                syst_name  = str(from_dict(syst, "name", ""))
                if syst_name == "":
                    sys.stderr.write('Ignoring invalid trunking system configuration: (wacn="0x%05x", sysid="0x%03x", name="%s")\n' % (syst_wacn, syst_sysid, syst_name))
                    continue
                else:
                    with self.systems_mutex:
                        syst_key = "%05x%03x" % (syst_wacn, syst_sysid)
                        sys.stderr.write('Adding trunked system (%s): wacn="0x%05x", sysid="0x%03x", name="%s"\n' % (syst_key, syst_wacn, syst_sysid, syst_name))
                        self.systems[syst_key] = p25_system(debug = self.debug,
                                                            wacn = syst_wacn,
                                                            sysid = syst_sysid,
                                                            config = syst,
                                                            rx_ctl = self)

        if 'sites' in config:
            for rx_site in config['sites']:
                sysname = from_dict(rx_site, "sitename", None)
                if sysname is None:
                    continue
                if sysname not in self.sites:
                    self.sites[sysname] = { 'site': None, 'receivers': [] }
                    self.sites[sysname]['site'] = p25_site(debug  = self.debug,
                                                           config = rx_site,
                                                           rx_ctl = self)
        else:
            sys.stderr.write('Warning: No trunked "sites" configuration entry found!\n')

        if 'streams' in config:
            str_id = 0
            for stream in config['streams']:
                str_name = str(from_dict(stream, 'name', str(str_id)))
                self.streams[str_id] = p25_stream(debug = self.debug,
                                                  str_id = str_id,
                                                  config = stream,
                                                  rx_ctl = self,
                                                  meta_streams = meta_streams)
                str_id += 1

    # add_receiver is called once per radio channel defined in cfg.json
    def add_receiver(self, msgq_id, config, freq = 0):
        if msgq_id in self.receivers:   # should be impossible
            return

        rx_site = None
        rx_rcvr = None
        rx_name = from_dict(config, 'name', str(msgq_id))
        rx_sysname = from_dict(config, 'trunking_sitename', "undefined")

        if rx_sysname in self.sites:    # known trunking site
            rx_site = from_dict(self.sites[rx_sysname], 'site', None)
            rx_rcvr = p25_receiver(debug         = self.debug,
                                   msgq_id       = msgq_id,
                                   frequency_set = self.frequency_set,
                                   fa_ctrl       = self.fa_ctrl,
                                   site          = rx_site,
                                   config        = config,
                                   freq          = freq)
            self.sites[rx_sysname]['receivers'].append(rx_rcvr)
        else:                           # undefined/mis-configured trunking sysname, or non-trunked system
            sys.stderr.write("Receiver '%s' configured with unknown trunking_sitename '%s'\n" % (rx_name, rx_sysname))

        conv_state = None
        if rx_rcvr is None:
            conv_state = {'tgid': None, 'srcaddr': 0, 'encrypted': 0,
                          'tag': 'Conventional', 'srctag': '', 'freq': freq, 'call_start': None}

        self.receivers[msgq_id] = {'msgq_id':    msgq_id,
                                   'config' :    config,
                                   'sysname':    rx_sysname,
                                   'rx_name':    rx_name,
                                   'rx_rcvr':    rx_rcvr,
                                   'conv_state': conv_state}

    # post_init is called once after all receivers have been created
    def post_init(self):
        for stream in self.streams.values():
            if self.debug >= 10:
                sys.stderr.write("%s [rx_ctl] post initialize stream [S%d]\n" % (log_ts.get(), stream.id))
            stream.post_init()
        for rx in self.receivers:
            if self.receivers[rx]['rx_rcvr'] is not None:
                if self.debug >= 10:
                    sys.stderr.write("%s [rx_ctl] post initialize receiver[%d]\n" % (log_ts.get(), rx))
                self.receivers[rx]['rx_rcvr'].post_init()
        if self.debug >= 10:
            sys.stderr.write("%s [rx_ctl] post initialize check control channel assignments\n" % (log_ts.get()))
        self.check_cc_assignments()

    def get_system(self, wacn, sysid):
        system_key = "%05x%03x" % (wacn, sysid)
        with self.systems_mutex:
            if system_key not in self.systems and "00000000" in self.systems:
                _system = self.systems['00000000']  # replace default key for first system with received wacn/sysid
                self.systems.pop("00000000", None)
                self.systems[system_key] = _system
            elif system_key not in self.systems:
                self.systems[system_key] = p25_system(self.debug, wacn, sysid, None, self)
        return self.systems[system_key]

    def get_system_by_name(self, sysname, allow_default = False):
        if allow_default == False and (sysname is None or sysname == ""):
            return None

        found_system = None
        for system in self.systems.values():
            if system.name == sysname:
                found_system = system
                break
        if not found_system and allow_default and len(self.systems) > 0:
            found_system = next(iter(self.systems.values()))
        return found_system

    def get_receiver_id_by_name(self, rcvr_name):
        found_rcvr = None
        for rx in self.receivers:
            if self.receivers[rx]['rx_name'] is not None:
                if self.receivers[rx]['rx_name'] == rcvr_name:
                    found_rcvr = rx
                    break
        return found_rcvr
        

    # process_qmsg is the main message dispatch handler connecting the 'radios' to python
    def process_qmsg(self, msg):
        curr_time = time.time()
        m_proto = ctypes.c_int16(msg.type() >> 16).value    # upper 16 bits of msg.type() is signed protocol
        if m_proto != 0: # P25 m_proto=0
            return

        m_type = ctypes.c_int16(msg.type() & 0xffff).value  # lower 16 bits is p25 duid
        m_rxid = int(msg.arg1()) >> 1                       # receiver's msgq_id
        m_ts = float(msg.arg2())                            # receive timestamp from frame_assembler

        updated = 0
        if m_rxid in self.receivers and self.receivers[m_rxid]['rx_rcvr'] is not None:
            if m_type in [7, 12, 18, 19]:                                                   # send signaling messages to p25_site object
                updated += self.sites[self.receivers[m_rxid]['sysname']]['site'].process_qmsg(msg, curr_time)
            else:
                updated += self.receivers[m_rxid]['rx_rcvr'].process_qmsg(msg, curr_time)   # send in-call messaging to p25_receiver objects

            if updated > 0:
                # Check for voice receiver assignments
                for stream in self.streams.values():
                    stream.scan_for_talkgroups(curr_time)

                # Check for control channel reassignment
                self.check_cc_assignments()

        elif m_rxid in self.receivers and self.receivers[m_rxid]['conv_state'] is not None:
            cs = self.receivers[m_rxid]['conv_state']
            if self.debug >= 5:
                sys.stderr.write("%s [%d] conv process_qmsg: type(%d)\n" % (log_ts.get(), m_rxid, m_type))
            if m_type == -1:                                        # channel idle/timeout
                cs['tgid']       = None
                cs['srcaddr']    = 0
                cs['encrypted']  = 0
                cs['tag']        = 'Conventional'
                cs['srctag']     = ''
                cs['call_start'] = None
                updated += 1
            elif m_type == -3:                                      # P25 call data (srcaddr, grpaddr, encryption)
                js = json.loads(msg.to_string())
                grpaddr   = from_dict(js, 'grpaddr',   0)
                srcaddr   = from_dict(js, 'srcaddr',   0)
                encrypted = from_dict(js, 'encrypted', 0)
                if self.debug >= 5:
                    sys.stderr.write("%s [%d] conv call data: grpaddr(%d) srcaddr(%d) encrypted(%d)\n" % (log_ts.get(), m_rxid, grpaddr, srcaddr, encrypted))
                if grpaddr != 0:
                    if cs['call_start'] is None or grpaddr != cs['tgid']:   # new call started
                        self.log_call(0, m_rxid, cs['freq'], 0, 0, grpaddr, '', srcaddr, '')
                        cs['call_start'] = curr_time
                        cs['tgid']       = grpaddr
                    cs['srcaddr']   = srcaddr
                    cs['encrypted'] = max(0, encrypted)
                    updated += 1
            elif m_type == 19:                                      # FDMA LCW — carries real TGID/srcaddr for conventional calls
                s = msg.to_string()
                lcw = s[2:]                                         # strip 2-byte NAC prefix
                pb_sf_lco = get_ordinals(lcw[0:1])
                if not (pb_sf_lco & 0x80):                          # skip encrypted LCW format
                    if pb_sf_lco == 0x00:                           # Group Voice Channel User
                        ga = get_ordinals(lcw[4:6])
                        sa = get_ordinals(lcw[6:9])
                        if self.debug >= 5:
                            sys.stderr.write("%s [%d] conv lcw(0x00): ga(%d) sa(%d)\n" % (log_ts.get(), m_rxid, ga, sa))
                        if ga != 0:
                            if cs['call_start'] is None or ga != cs['tgid']:
                                self.log_call(0, m_rxid, cs['freq'], 0, 0, ga, '', sa, '')
                                cs['call_start'] = curr_time
                                cs['tgid']       = ga
                            cs['srcaddr'] = sa
                            updated += 1

        if curr_time > (self.cleanup_timer + CLEANUP_TIMER):
            for stream in self.streams.values():
                stream.check_expired_hold(time.time())
            self.cleanup_timer = curr_time

    # Check for control channel assignments to idle receivers
    def check_cc_assignments(self):
        for p25_sysname in self.sites:
            p25_site = self.sites[p25_sysname]['site']
            if p25_site.cc_msgq_id is None:
                if self.debug >= 10:
                    sys.stderr.write("%s [%s] needs control channel receiver\n" % (log_ts.get(), p25_sysname))
                for rx in self.sites[p25_sysname]['receivers']:
                    if rx.tuner_idle:
                        if self.debug >= 10:
                            sys.stderr.write("%s [%s] attempt to assign control channel receiver[%d]\n" % (log_ts.get(), p25_sysname, rx.msgq_id))
                        rx.tune_cc(p25_site.get_cc(rx.msgq_id))
                        break
                    else:
                        if self.debug >= 10:
                            sys.stderr.write("%s [%s] receiver[%d] not idle\n" % (log_ts.get(), p25_sysname, rx.msgq_id))
            if p25_site.cc_msgq_id is None: # no receivers assigned
                if self.debug >= 10:
                    sys.stderr.write("%s [%s] has no idle receivers for control channel monitoring\n" % (log_ts.get(), p25_sysname))

    # ui_command handles all requests from user interface
    def ui_command(self, cmd, data, str_id):
        d = {}
        curr_time = time.time()
        if cmd in 'skip lockout hold whitelist reload'.split():
            d['json_type'] = 'ok'
            if str_id in self.streams and self.streams[str_id] is not None:
                self.streams[str_id].ui_command(cmd = cmd, data = data, curr_time = curr_time)    # Dispatch command to the intended stream
        elif cmd == 'get_sub_reg':
            d['json_type'] = 'sub_reg'
            if data == 1:   # querying for a single site based on supplied numeric id of receiver
                if str_id in self.receivers:
                    site = self.receivers[str_id]['rx_rcvr'].site
                    d[site.sysname] = json.loads(site.get_sub_reg())
            else:           # querying all sites
                for site in self.sites:
                    d[self.sites[site]['site'].sysname] = json.loads(self.sites[site]['site'].get_sub_reg())

        # Check for control channel reassignment
        self.check_cc_assignments()
        return json.dumps(d)

    def to_json(self):
        d = {'json_type': 'trunk_update'}
        syid = 0
        for site in self.sites:
            d[syid] = json.loads(self.sites[site]['site'].to_json())
            syid += 1
        d['nac'] = 0
        return json.dumps(d)

    def dump_tgids(self):
        for site in self.sites:
            self.sites[site]['site'].dump_tgids()
            self.sites[site]['site'].dump_patches()
            self.sites[site]['site'].dump_wuids()
            self.sites[site]['site'].dump_rids()
            self.sites[site]['site'].sourceid_history.dump()

    def get_chan_status(self):
        d = {'json_type': 'channel_update'}
        strm_ids = []
        for stream in self.streams.values():
            strm_ids.append(stream.get_status())

        rcvr_ids = []
        for rcvr in self.receivers:
            rcvr_name = from_dict(self.receivers[rcvr]['config'], 'name', "")
            if self.receivers[rcvr]['rx_rcvr'] is not None:
                rcvr_ids.append(self.receivers[rcvr]['rx_rcvr'].get_status())
            elif self.receivers[rcvr]['conv_state'] is not None:
                cs = self.receivers[rcvr]['conv_state']
                sysname = from_dict(self.receivers[rcvr]['config'], 'trunking_sitename', '') or rcvr_name
                rcvr_ids.append({
                    'freq':         cs['freq'],
                    'tdma':         0,
                    'tgid':         cs['tgid'],
                    'system':       sysname,
                    'tag':          cs['tag'],
                    'srcaddr':      cs['srcaddr'],
                    'svcopts':      0,
                    'srctag':       cs['srctag'],
                    'encrypted':    cs['encrypted'],
                    'emergency':    0,
                    'hold_tgid':    0,
                    'mode':         None,
                    'msgqid':       rcvr,
                    'name':         rcvr_name,
                    'conventional': True,
                })
        d['streams'] = strm_ids
        d['channels'] = rcvr_ids
        return json.dumps(d)

    def set_debug(self, dbglvl):
        self.debug = dbglvl
        for systm in self.systems.values():
            systm.set_debug(dbglvl)
        for stream in self.streams.values():
            stream.set_debug(dbglvl)
        for rx_sys in self.sites:
            if self.sites[rx_sys]['site'] is not None:
                self.sites[rx_sys]['site'].set_debug(dbglvl)
        for rcvr in self.receivers:
            if self.receivers[rcvr]['rx_rcvr'] is not None:
                self.receivers[rcvr]['rx_rcvr'].set_debug(dbglvl)

    def get_call_log(self):
        d = {'json_type': 'call_log'}
        with self.call_log_mutex:
            d['log'] = list(self.call_log)
            self.call_log.clear()
        return json.dumps(d)

    def log_call(self, sysid, rcvr, freq, slot, prio, tgid, tgtag, rid, rtag):
        with self.call_log_mutex:
            self.call_log.append({ "time":    time.time(),
                                   "sysid":   sysid,
                                   "rcvr":    rcvr,
                                   "rcvrtag": from_dict(self.receivers[rcvr]['config'], 'name', ""),
                                   "freq":    freq,
                                   "slot":    slot,
                                   "prio":    prio,
                                   "tgid":    tgid,
                                   "tgtag":   tgtag,
                                   "rid":     rid,
                                   "rtag":    rtag })

#################
# P25 system class - owner of talkgroups and sourceids
class p25_system(object):
    def __init__(self, debug, wacn, sysid, config = None, rx_ctl = None):
        self.debug = debug
        self.config = config
        self.rx_ctl = rx_ctl
        self.talkgroups = {}
        self.talkgroups_mutex = TimeoutLock(timeout=1.0)
        self.sourceids = {}
        self.sourceids_mutex = TimeoutLock(timeout=1.0)
        self.sysid = sysid
        self.wacn = wacn
        self.name = str(from_dict(config, 'name', ("%05x%03x" % (wacn, sysid))))
        self.crypt_behavior = int(from_dict(self.config, 'crypt_behavior', 2))

        tags_file = str(from_dict(config, 'tgid_tags_file', ""))
        if tags_file != "":
            sys.stderr.write("%s [%s] reading trunked system tgid_tags_file: %s\n" % (log_ts.get(), self.name, tags_file))
            with self.talkgroups_mutex:
                read_tags_file(tags_file, self.talkgroups, ("%s [%s]" % (log_ts.get(), self.name)), self.debug)

        rids_file = str(from_dict(config, 'rid_tags_file', ""))
        if rids_file != "":
            sys.stderr.write("%s [%s] reading trunked system rid_tags_file: %s\n" % (log_ts.get(), self.name, rids_file))
            with self.sourceids_mutex:
                read_rids_file(rids_file, self.sourceids, ("%s [%s]" % (log_ts.get(), self.name)), self.debug)

    def find_receiver(self, tgid, current_receiver = None):
        if tgid is None or tgid not in self.talkgroups or len(self.talkgroups[tgid]['sites']) == 0:
            return None

        with self.talkgroups_mutex:
            site_list = self.talkgroups[tgid]['sites']
            site_listing = []
            for site in site_list:
                site_listing.append(site.get_rfss_key())
            receiver_list = []
            for rcvr in self.rx_ctl.receivers.values():
                if rcvr['rx_rcvr'].site not in site_list or (rcvr['rx_rcvr'].current_tgid is not None and rcvr['rx_rcvr'].current_tgid != tgid):
                    continue
                receiver_list.append(rcvr['rx_rcvr'])

        if len(receiver_list) == 0:
            if self.debug > 10:
                sys.stderr.write("%s [%s] find_receiver: tg(%d) is active on sites: (%s) no receivers available\n" % (log_ts.get(), self.name, tgid, site_listing))
            return None

        if current_receiver is not None and current_receiver.site.priority <= receiver_list[0].site.priority:
            if self.debug > 10:
                sys.stderr.write("%s [%s] find_receiver: tg(%d) is active on sites: (%s) receiver: (%d) retained\n" % (log_ts.get(), self.name, tgid, site_listing, current_receiver.msgq_id))
            return current_receiver
        
        if self.debug > 10:
            sys.stderr.write("%s [%s] find_receiver: tg(%d) is active on sites: (%s) receiver: (%d) available\n" % (log_ts.get(), self.name, tgid, site_listing, receiver_list[0].msgq_id))

        return receiver_list[0]

    def get_talkgroups(self):
        return self.talkgroups

    def get_talkgroups_mutex(self):
        return self.talkgroups_mutex

    def get_sourceids(self):
        return self.sourceids

    def get_sourceids_mutex(self):
        return self.sourceids_mutex

    def get_crypt_behavior(self):
        return self.crypt_behavior

    def get_rid_tag(self, srcaddr):
        if srcaddr is None or srcaddr not in self.sourceids:
            return ""
        else:
            return self.sourceids[srcaddr]['tag']

    def set_debug(self, debug):
        self.debug = debug

#################
# P25 stream class
class p25_stream(object):
    def __init__(self, debug, str_id, config, rx_ctl, meta_streams = {}):
        self.debug = debug
        self.id = str_id
        self.config = config
        self.rx_ctl = rx_ctl
        self.meta_q = None
        self.receiver = None
        self.name                = str(from_dict(config, 'name', str(str_id)))
        self.conventional_ch     = str(from_dict(config, 'conventional_channel', ""))
        self.conventional_ch_id  = None
        self.system_name         = str(from_dict(config, 'system', ""))
        self.system = self.rx_ctl.get_system_by_name(self.system_name, True) if self.conventional_ch == "" else None
        self.destination         = str(from_dict(config, 'destination', ""))
        self.meta_stream         = str(from_dict(config, 'meta_stream_name', ""))
        self.whitelist_file_name = str(from_dict(config, 'whitelist', ""))
        self.blacklist_file_name = str(from_dict(config, 'blacklist', ""))
        self.whitelist = None
        self.blacklist = {}
        self.skiplist = {}
        self.crypt_behavior = self.system.get_crypt_behavior() if self.system is not None else 2
        self.current_tgid = None
        self.hold_tgid = None
        self.hold_until = 0.0
        self.hold_mode = False
        self.tgid_hold_time = float(from_dict(self.config, 'tgid_hold_time', TGID_HOLD_TIME))
        if self.system is not None:
            sys.stderr.write("%s [S%d] creating trunked stream (%s) attached to system (%s)\n" % (log_ts.get(), self.id, self.name, self.system.name))
        else:
            sys.stderr.write('%s [S%d] creating trunked stream (%s)\n' % (log_ts.get(), self.id, self.name))

        self.load_bl_wl()

        if self.meta_stream in meta_streams:
            self.meta_q = meta_streams[self.meta_stream][1] # self.meta_streams is a dictionary of tuples

        if self.meta_q is None or self.meta_stream == "":
            sys.stderr.write("%s [S%d] metadata updates not enabled\n" % (log_ts.get(), self.id))
        else:
            sys.stderr.write("%s [S%d] metadata stream: %s\n" % (log_ts.get(), self.id, self.meta_stream))
        meta_update(self.meta_q, str_id=self.id, debug=self.debug)

    def set_debug(self, dbglvl):
        self.debug = dbglvl

    def load_bl_wl(self):
        if self.blacklist_file_name != "":
            sys.stderr.write("%s [S%d] reading stream blacklist file: %s\n" % (log_ts.get(), self.id, self.blacklist_file_name))
            self.blacklist = get_int_dict(self.blacklist_file_name, self.id)

        if self.whitelist_file_name != "":
            sys.stderr.write("%s [S%d] reading stream whitelist file: %s\n" % (log_ts.get(), self.id, self.whitelist_file_name))
            self.whitelist = get_int_dict(self.whitelist_file_name, self.id)

    def post_init(self):
        self.init_destination()
        if self.conventional_ch != "":  # Non-trunked (conventional) channel
            self.conventional_ch_id = self.rx_ctl.get_receiver_id_by_name(self.conventional_ch)
            if self.destination != "" and self.rx_ctl.fa_ctrl is not None and self.conventional_ch_id is not None:
                self.rx_ctl.fa_ctrl({'tuner': self.conventional_ch_id, 'cmd': 'set_destination', 'destination': self.destination})

    def init_destination(self):
        if self.debug >= 1:
            sys.stderr.write("%s [S%d] post initialize stream destination (%s)\n" % (log_ts.get(), self.id, self.destination))
        if self.destination is not None and self.destination != "" and self.rx_ctl.fa_ctrl is not None:
            self.rx_ctl.fa_ctrl({'tuner': self.id, 'cmd': 'init_destination', 'destination': self.destination})

    def add_skiplist(self, tgid, end_time=None):
        if not tgid or (tgid <= 0) or (tgid > 65535):
            if self.debug > 1:
                sys.stderr.write("%s [S%d] skiplist tgid(%d) out of range (1-65535)\n" % (log_ts.get(), self.id, tgid))
            return
        if tgid in self.skiplist:
            return
        self.skiplist[tgid] = end_time
        if self.debug > 1:
            sys.stderr.write("%s [S%d] skiplisting: tgid(%d)\n" % (log_ts.get(), self.id, tgid))
        if self.current_tgid and self.current_tgid in self.skiplist:
            self.expire_talkgroup(reason = "skiplisted")
            self.hold_mode = False
            self.hold_tgid = None
            self.hold_until = time.time()

    def add_blacklist(self, tgid, end_time=None):
        if not tgid or (tgid <= 0) or (tgid > 65535):
            if self.debug > 1:
                sys.stderr.write("%s [S%d] blacklist tgid(%d) out of range (1-65535)\n" % (log_ts.get(), self.id, tgid))
            return
        if tgid in self.blacklist:
            return
        if end_time is None and self.whitelist and tgid in self.whitelist:
            self.whitelist.pop(tgid)
            if self.debug > 1:
                sys.stderr.write("%s [S%d] de-whitelisting: tgid(%d)\n" % (log_ts.get(), self.id, tgid))
            if len(self.whitelist) == 0:
                self.whitelist = None
                if self.debug > 1:
                    sys.stderr.write("%s removing empty whitelist\n" % log_ts.get())
        self.blacklist[tgid] = end_time
        if self.debug > 1:
            sys.stderr.write("%s [S%d] blacklisting: tgid(%d)\n" % (log_ts.get(), self.id, tgid))
        if self.current_tgid and self.current_tgid in self.blacklist:
            self.expire_talkgroup(reason = "blacklisted", auto_hold = False)
            self.hold_mode = False

    def add_whitelist(self, tgid):
        if not tgid or (tgid <= 0) or (tgid > 65535):
            if self.debug > 1:
                sys.stderr.write("%s [S%d] whitelist tgid(%d) out of range (1-65535)\n" % (log_ts.get(), self.id, tgid))
            return
        if self.blacklist and tgid in self.blacklist:
            self.blacklist.pop(tgid)
            if self.debug > 1:
                sys.stderr.write("%s [S%d] de-blacklisting: tgid(%d)\n" % (log_ts.get(), self.id, tgid))
        if self.whitelist is None:
            self.whitelist = {}
        if tgid in self.whitelist:
            return
        self.whitelist[tgid] = None
        if self.debug > 1:
            sys.stderr.write("%s [S%d] whitelisting: tgid(%d)\n" % (log_ts.get(), self.id, tgid))
        if self.current_tgid and self.current_tgid not in self.whitelist:
            self.expire_talkgroup(reason = "not whitelisted")
            self.hold_mode = False
            self.hold_tgid = None
            self.hold_until = time.time()

    def blacklist_update(self, start_time):
        expired_tgs = [tg for tg in list(self.blacklist.keys())
                            if self.blacklist[tg] is not None
                            and self.blacklist[tg] < start_time]
        for tg in expired_tgs:
            self.blacklist.pop(tg)
            if self.debug > 1:
                sys.stderr.write("%s [S%d] removing expired blacklist: tg(%d)\n" % (log_ts.get(), self.id, tg));

    def skiplist_update(self, start_time):
        expired_tgs = [tg for tg in list(self.skiplist.keys())
                            if self.skiplist[tg] is not None
                            and self.skiplist[tg] < start_time]
        for tg in expired_tgs:
            self.skiplist.pop(tg)
            if self.debug > 1:
                sys.stderr.write("%s [S%d] removing expired skiplist: tg(%d)\n" % (log_ts.get(), self.id, tg));

    def check_expired_hold(self, curr_time):
        if self.debug > 10:
            sys.stderr.write("%s [S%d] check_expired_hold: hold_tgid(%s), hold_until(%s)\n" % (log_ts.get(), self.id, self.hold_tgid, self.hold_until))

        # check for zombie tgids (not held and no recent signaling updates received)
        if self.hold_tgid is None and self.current_tgid is not None and curr_time > (self.system.talkgroups[self.current_tgid]['time'] + STRM_EXPIRY_TIME):
            if self.receiver is not None:
                msgq_id = self.receiver.msgq_id
                tgid = self.current_tgid
                self.receiver.expire_talkgroup(tgid=tgid, update_meta=True, reason="zombie", auto_hold=False)
                if self.debug > 1:
                    sys.stderr.write("%s [S%d] expire zombie: tg(%s), rcvr(%d)\n" % (log_ts.get(), self.id, tgid, msgq_id))
            else:
                self.expire_talkgroup(tgid=tgid, update_meta=True, reason="zombie", auto_hold=False)
                if self.debug > 1:
                    sys.stderr.write("%s [S%d] expire zombie: tg(%s), rcvr(None)\n" % (log_ts.get(), self.id, tgid))
        
        # check for expired holds
        if self.hold_tgid is not None and (self.hold_until <= curr_time):
            if self.debug > 10:
                sys.stderr.write("%s [S%d] expire hold: tg(%d)\n" % (log_ts.get(), self.id, self.hold_tgid))
            self.hold_tgid = None
            self.hold_mode = False
            meta_update(self.meta_q,str_id=self.id, debug=self.debug)

    def find_talkgroup(self, start_time, tgid=None, hold=False):
        if self.system is None or self.system.talkgroups is None:
            return None, None

        tgt_tgid = None
        self.skiplist_update(start_time)
        self.blacklist_update(start_time)

        with self.system.talkgroups_mutex:
            if (tgid is not None) and (tgid in self.system.talkgroups) and ((self.system.talkgroups[tgid]['receiver'] is None) or (self.system.talkgroups[tgid]['receiver'] == self.receiver)):
                tgt_tgid = tgid

            for active_tgid in self.system.talkgroups:
                if hold:
                    break
                if self.system.talkgroups[active_tgid]['time'] < start_time:
                    continue
                if active_tgid in self.skiplist:
                    continue
                if active_tgid in self.blacklist and (not self.whitelist or active_tgid not in self.whitelist):
                    continue
                if self.whitelist and active_tgid not in self.whitelist and active_tgid != 0xffff:  # ALL group (AABC-D 2.3.16)
                    continue
                if (self.crypt_behavior > 1) and ((self.system.talkgroups[active_tgid]['svcopts'] & 0x40) == 0x40):
                    continue
                if tgt_tgid is None:
                    if self.system.talkgroups[active_tgid]['receiver'] is None:
                        tgt_tgid = active_tgid
                        continue
                elif (self.system.talkgroups[active_tgid]['prio'] < self.system.talkgroups[tgt_tgid]['prio']) and (self.system.talkgroups[active_tgid]['receiver'] is None):
                    tgt_tgid = active_tgid
                   
            if tgt_tgid is not None and self.system.talkgroups[tgt_tgid]['time'] >= start_time:
                return tgt_tgid, self.system.talkgroups[tgt_tgid]['srcaddr']
        return None, None

    def scan_for_talkgroups(self, curr_time):
        self.check_expired_hold(curr_time)
        hold_active = True if self.hold_tgid is not None and self.hold_mode is True else False  # manual holds are not pre-emptable
        tgid_target = self.hold_tgid if self.hold_tgid is not None else self.current_tgid       # auto hold vs call in progress
        freq, slot = None, None
        tgid, src = self.find_talkgroup(curr_time, tgid=tgid_target, hold=hold_active)

        # No call
        if tgid is None:
            return

        # Check active call for receiver change based on site priority
        if self.current_tgid is not None and self.current_tgid == tgid:
            preferred_receiver = self.system.find_receiver(tgid, self.receiver)
            if self.receiver == preferred_receiver:                                             # receiver unchanged, nothing to do
                return
            current_receiver = self.receiver
            current_receiver.release_stream()                                                   # release audio stream
            current_receiver.idle_rx()                                                          # idle old receiver
            self.receiver = preferred_receiver
            self.receiver.set_stream(self)                                                      # claim the audio stream
            freq, slot = self.receiver.get_freq_slot(tgid)
            self.receiver.tune_voice(freq, tgid, slot, self.destination)                        # tune the new receiver
            if self.debug > 0:
                sys.stderr.write("%s [S%d] recvr change:  tg(%d), rid(%d), freq(%f), slot(%s), prio(%d), rcvr(%d)\n" % (log_ts.get(), self.id, tgid, self.system.talkgroups[tgid]['srcaddr'], (freq/1e6), get_slot(slot), self.system.talkgroups[tgid]['prio'], preferred_receiver.msgq_id))
            return

        # Set up new call, either from idle or after preempting an existing call
        if self.current_tgid is None:
            self.receiver = self.system.find_receiver(tgid)
            if self.receiver is None:   # no receivers available
                if self.debug > 0:
                    sys.stderr.write("%s [S%d] voice update:  no receivers available for tg(%d)\n" % (log_ts.get(), self.id, tgid))
                return
            self.receiver.set_stream(self)
            freq, slot = self.receiver.get_freq_slot(tgid)
            self.receiver.tune_voice(freq, tgid, slot, self.destination)
            self.current_tgid = tgid
            self.receiver.log_call(freq, slot, self.system.talkgroups[tgid]['prio'], tgid, self.system.talkgroups[tgid]['srcaddr'])
            if self.debug > 0:
                sys.stderr.write("%s [S%d] voice update:  tg(%d), rid(%d), freq(%f), slot(%s), prio(%d), rcvr(%d)\n" % (log_ts.get(), self.id, tgid, self.system.talkgroups[tgid]['srcaddr'], (freq/1e6), get_slot(slot), self.system.talkgroups[tgid]['prio'], self.receiver.msgq_id))
        else:
            if self.receiver is not None:
                self.receiver.expire_talkgroup(update_meta=False, reason="preempt") # release the previous call before looking for a receiver
            self.receiver = self.system.find_receiver(tgid)
            if self.receiver is None:   # no receivers available
                if self.debug > 0:
                    sys.stderr.write("%s [S%d] voice preempt: no receivers available for tg(%d)\n" % (log_ts.get(), self.id, tgid))
                return
            self.receiver.set_stream(self)
            freq, slot = self.receiver.get_freq_slot(tgid)
            self.receiver.tune_voice(freq, tgid, slot, self.destination)
            self.current_tgid = tgid
            self.receiver.log_call(freq, slot, self.system.talkgroups[tgid]['prio'], tgid, self.system.talkgroups[tgid]['srcaddr'])
            if self.debug > 0:
                sys.stderr.write("%s [S%d] voice preempt: tg(%d), rid(%d), freq(%f), slot(%s), prio(%d), rcvr(%d)\n" % (log_ts.get(), self.id, tgid, self.system.talkgroups[tgid]['srcaddr'], (freq/1e6), get_slot(slot), self.system.talkgroups[tgid]['prio'], self.receiver.msgq_id))

        meta_update(self.meta_q, tgid=tgid, tag=self.system.talkgroups[tgid]['tag'], rid=self.system.talkgroups[tgid]['srcaddr'], rtag=self.system.get_rid_tag(self.system.talkgroups[tgid]['srcaddr']), str_id=self.id, debug=self.debug)

    def expire_talkgroup(self, tgid=None, update_meta = True, reason="unk", auto_hold = True):
        if self.current_tgid is None:
            return

        with self.system.talkgroups_mutex:
            if self.current_tgid not in self.system.talkgroups: # This shouldn't be possible, but check anyway
                add_default_tgid(self.system.talkgroups, tgid)  # to prevent a traceback

            self.system.talkgroups[self.current_tgid]['sites'] = []
            self.system.talkgroups[self.current_tgid]['receiver'] = None
            self.system.talkgroups[self.current_tgid]['rfss_site_info'] = {} #FIXME what happens when only one site stops carrying traffic for a specific tgid?
            self.system.talkgroups[self.current_tgid]['srcaddr'] = 0
            self.system.talkgroups[self.current_tgid]['svcopts'] = 0x4
        if self.debug > 1:
            sys.stderr.write("%s [S%d] releasing:  tg(%d), reason(%s)\n" % (log_ts.get(), self.id, self.current_tgid, reason))
        if self.hold_mode is False:
            # Commanded tgid hold inactive
            if auto_hold:
                self.hold_tgid = self.current_tgid
                self.hold_until = time.time() + self.tgid_hold_time
            else:
                self.hold_tgid = None
                self.hold_until = time.time()
        else:
            # Commanded tgid hold active
            pass

        self.current_tgid = None

        if reason == "preempt":                             # Do not retune or update metadata if in middle of tuning to a different tgid
            return

        if self.hold_tgid is not None:
            meta_update(self.meta_q, tgid=self.hold_tgid, tag=self.system.talkgroups[self.hold_tgid]['tag'], str_id=self.id, debug=self.debug)
        else:
            meta_update(self.meta_q, str_id=self.id, debug=self.debug)

    def hold_talkgroup(self, tgid, curr_time):
        update_meta = False
        if tgid > 0:
            with self.system.talkgroups_mutex:
                add_default_tgid(self.system.talkgroups, tgid)
            self.hold_tgid = tgid
            self.hold_until = curr_time + 86400 * 10000
            self.hold_mode = True
            if self.debug > 1:
                sys.stderr.write ('%s [S%d] set hold tg(%d) until %f\n' % (log_ts.get(), self.id, self.hold_tgid, self.hold_until))
            if self.current_tgid != self.hold_tgid:
                self.expire_talkgroup(reason="new hold", auto_hold = False)
            update_meta = True
        elif self.hold_mode is False:
            if self.current_tgid:
                self.hold_tgid = self.current_tgid
                self.hold_until = curr_time + 86400 * 10000
                self.hold_mode = True
                if self.debug > 1:
                    sys.stderr.write ('%s [S%d] set hold tg(%d) until %f\n' % (log_ts.get(), self.id, self.hold_tgid, self.hold_until))
                update_meta = True
        elif self.hold_mode is True:
            if self.debug > 1:
                sys.stderr.write ('%s [S%d] clear hold tg(%d)\n' % (log_ts.get(), self.id, self.hold_tgid))
            self.hold_tgid = None
            self.hold_until = curr_time
            self.hold_mode = False
            self.expire_talkgroup(reason="clear hold", auto_hold = False)
            update_meta = True

        if update_meta:
            if self.hold_tgid is not None and self.current_tgid != self.hold_tgid:
                meta_update(self.meta_q, tgid=self.hold_tgid, tag=self.system.talkgroups[self.hold_tgid]['tag'], str_id=self.id, debug=self.debug)
            elif self.hold_tgid is None:
                meta_update(self.meta_q, str_id=self.id, debug=self.debug)

    def get_status(self):
        if self.debug > 10:
            sys.stderr.write("%s [S%d] get_status: stream current_tgid=%s, receiver=%s\n" % (log_ts.get(), self.id, self.current_tgid, (self.receiver.msgq_id if self.receiver is not None else "None")))

        stream_status = {}
        if self.system is None: # P25 Conventional
            stream_status['name'] = self.name
            stream_status['destination'] = self.destination
            stream_status['system'] = ""
            stream_status['receiver'] = self.receiver.msgq_id if self.receiver is not None else self.conventional_ch_id
            stream_status['tgid'] = self.current_tgid
            stream_status['tag'] = None
            stream_status['srcaddr'] = 0
            stream_status['srctag'] = ""
            stream_status['sites'] = []
            stream_status['svcopts'] = 0
            stream_status['hold_tgid'] = 0
            stream_status['encrypted'] = 0
            stream_status['emergency'] = 0
            stream_status['stream'] = self.meta_stream
            stream_status['strid'] = self.id
        else:                   # P25 Trunking
            with self.system.talkgroups_mutex:
                _tgid = self.hold_tgid if self.hold_tgid is not None else self.current_tgid
                _siteslist = []
                if _tgid is not None:
                    for site in self.system.talkgroups[_tgid]['sites']:
                        _siteslist.append(site.get_rfss_key())
                stream_status['name'] = self.name
                stream_status['destination'] = self.destination
                stream_status['system'] = self.system_name
                stream_status['receiver'] = self.receiver.msgq_id if self.receiver is not None else None
                stream_status['tgid'] = _tgid
                stream_status['tag'] = self.system.talkgroups[_tgid]['tag'] if _tgid is not None else "Idle"
                stream_status['srcaddr'] = self.system.talkgroups[self.current_tgid]['srcaddr'] if self.current_tgid is not None else 0
                stream_status['srctag'] = self.system.get_rid_tag(self.system.talkgroups[self.current_tgid]['srcaddr']) if self.current_tgid is not None else ""
                stream_status['sites'] = _siteslist
                stream_status['svcopts'] = self.system.talkgroups[self.current_tgid]['svcopts'] if self.current_tgid is not None else 0
                stream_status['hold_tgid'] = self.hold_tgid if self.hold_tgid is not None else 0
                stream_status['encrypted'] = self.system.talkgroups[self.current_tgid]['encrypted'] if self.current_tgid is not None else 0
                stream_status['emergency'] = (stream_status['svcopts'] >> 7) & 0x1
                stream_status['stream'] = self.meta_stream
                stream_status['strid'] = self.id

        return stream_status

    def ui_command(self, cmd, data, curr_time):
        if self.debug > 10:
            sys.stderr.write("%s [S%d] ui_command: cmd(%s), data(%d), time(%f)\n" % (log_ts.get(), self.id, cmd, data, curr_time))
        if cmd == 'hold':
            self.hold_talkgroup(int(data), curr_time)
        elif cmd == 'whitelist':
            self.add_whitelist(int(data))
        elif cmd == 'skip':
            if self.current_tgid is not None:
                self.add_skiplist(self.current_tgid, curr_time + TGID_SKIP_TIME)
        elif cmd == 'lockout':
            if (data == 0) and self.current_tgid is not None:
                self.add_blacklist(self.current_tgid)
            elif data > 0:
                self.add_blacklist(int(data))
        elif cmd == 'reload':
            self.blacklist = {}
            self.whitelist = None
            self.load_bl_wl()

#################
# P25 site class
class p25_site(object):
    def __init__(self, debug, config, rx_ctl = None):
        self.config = config
        self.debug = debug
        self.system = None
        self.rx_ctl = rx_ctl
        self.freq_table = {}
        self.voice_frequencies = {}
        self.priority = from_dict(config, "priority", 3)    # relative priority vs other sites
        self.talkgroups = None
        self.talkgroups_mutex = None
        self.sourceids = None
        self.sourceid_history = rid_history(self.sourceids, 10)
        self.registered_suids = {}
        self.registered_wuids = {}
        self.expire_registrations_check = time.time()
        self.suids_mutex = TimeoutLock(timeout=1.0)
        self.patches = {}
        self.patches_mutex = TimeoutLock(timeout=1.0)
        self.crypt_behavior = 1
        self.crypt_keys = {}
        self.cc_rate = 4800
        self.cc_list = []
        self.cc_index = -1
        self.cc_timeouts = 0
        self.cc_msgq_id = None
        self.last_tsbk = 0.0
        self.secondary = {}
        self.adjacent = {}
        self.adjacent_data = {}
        self.rfss_syid = 0
        self.rfss_rfid = 0
        self.rfss_stid = 0
        self.rfss_chan = 0
        self.rfss_txchan = 0
        self.rfss_network_active = None  # RFSS_STS_BCST 'A' bit: 1 = active RFSS link, 0 = failsoft
        self.rfss_lra = None             # Location Registration Area (RFSS/NET_STS octet 2)
        self.sys_service_class = None    # SYS_SRV_BCST 'services available' (24-bit field)
        self.utc_offset_min = None       # TIME_DATE_ANN local time offset (signed minutes)
        self.encryption_algid = None     # P_PARM_BCST algid: set => encrypted control channel
        self.ns_syid = int(ast.literal_eval(from_dict(config, "sysid", "0")))
        self.ns_wacn = int(ast.literal_eval(from_dict(config, "wacn", "0")))
        self.ns_chan = 0
        self.ns_valid = False
        self.rx_cc_freq = None
        self.rx_sys_id = None
        self.sysname = from_dict(config, "sitename", "P25 Site")
        self.callsign = ""
        self.nac = int(ast.literal_eval(from_dict(config, "nac", "0")))
        if self.nac in (0xf7e, 0xf7f):  # "any NAC" (as in p25_framer): learn the real one from the control channel
            self.nac = 0
        self.last_expiry_check = 0.0
        self.stats = {}
        self.stats['tsbk_count'] = 0

        sys.stderr.write("%s [%s] Initializing P25 site\n" % (log_ts.get(), self.sysname))

        if 'band_plan' in self.config:
            band_plan = self.config['band_plan']
            for k in band_plan:     # JSON hack; re-write band_plan keys as integers into the freq_table
                self.freq_table[int(k)] = band_plan[k]

        self.tdma_cc = bool(from_dict(self.config, 'tdma_cc', False)) 
        if self.tdma_cc:
            self.cc_rate = 6000

        self.crypt_behavior = int(from_dict(self.config, 'crypt_behavior', 1))

        if self.nac != 0 and self.ns_wacn != 0 and self.ns_syid != 0:   # Only occurs if wacn, sysid, nac values are pre-defined in the trunking configuration file
            self.set_ns_valid()                                         # otherwise will be initialized dynamically once network status broadcast has been received

        cc_list = from_dict(self.config, 'control_channel_list', "")
        if cc_list == "":
            sys.stderr.write("Aborting. P25 Trunking 'control_channel_list' parameter is empty or not found\n")
            sys.exit(1)

        for f in cc_list.split(','):
            self.cc_list.append(get_frequency(f))
        self.next_cc()

    def set_ns_valid(self):
        if self.ns_valid == False:
            # Find or initialize our trunked system using current values of ns_wacn, ns_syid
            if self.debug > 1:
                sys.stderr.write("%s [%s] retrieving trunked system information for wacn=%05x, sysid=%03x\n" % (log_ts.get(), self.sysname, self.ns_wacn, self.ns_syid))
            self.system = self.rx_ctl.get_system(self.ns_wacn, self.ns_syid)
            self.talkgroups = self.system.get_talkgroups()
            self.talkgroups_mutex = self.system.get_talkgroups_mutex()
            self.sourceids = self.system.get_sourceids()
            self.sourceids_mutex = self.system.get_sourceids_mutex()

            if 'tgid_tags_file' in self.config and self.config['tgid_tags_file'] != "":
                sys.stderr.write("%s [%s] reading site tgid_tags_file: %s\n" % (log_ts.get(), self.sysname, self.config['tgid_tags_file']))
                with self.talkgroups_mutex:
                    read_tags_file(self.config['tgid_tags_file'], self.talkgroups, ("%s [%s]" % (log_ts.get(), self.sysname)), self.debug)

            if 'rid_tags_file' in self.config and self.config['rid_tags_file'] != "":
                sys.stderr.write("%s [%s] reading site rid_tags_file: %s\n" % (log_ts.get(), self.sysname, self.config['rid_tags_file']))
                read_rids_file(self.config['rid_tags_file'], self.sourceids, ("%s [%s]" % (log_ts.get(), self.sysname)), self.debug)

            self.crypt_behavior = self.system.get_crypt_behavior()
            self.ns_valid = True

    def set_debug(self, dbglvl):
        self.debug = dbglvl

    def log_call(self, rcvr, freq, slot, prio, tgid, rid):
        if self.talkgroups is None:
            return
        self.rx_ctl.log_call(self.ns_syid, rcvr, freq, slot, prio, tgid, self.talkgroups[tgid]['tag'], rid, self.get_rid_tag(rid))

    def get_rfss_key(self):
        return ("%d/%d" % (self.rfss_rfid, self.rfss_stid)) #do we need to validate self.ns_valid?

    def get_talkgroups(self):
        return self.talkgroups

    def get_crypt_behavior(self):
        return self.crypt_behavior
    
    def get_tdma_params(self):
        return self.nac, self.ns_wacn, self.ns_syid, self.ns_valid

    def get_tdma_slot(self, id):
        table = (id >> 12) & 0xf
        channel = id & 0xfff
        if table not in self.freq_table:
            return None
        if 'tdma' not in self.freq_table[table]:
            return None
        if self.freq_table[table]['tdma'] < 2:
            return None
        return channel & 1 #TODO: won't work with more than 2 slots per channel

    def channel_id_to_frequency(self, id):
        table = (id >> 12) & 0xf
        channel = id & 0xfff
        if table not in self.freq_table:
            return None
        if 'tdma' not in self.freq_table[table]:
            return self.freq_table[table]['frequency'] + self.freq_table[table]['step'] * channel
        return self.freq_table[table]['frequency'] + self.freq_table[table]['step'] * int(channel / self.freq_table[table]['tdma'])

    def channel_id_to_string(self, id):
        f = self.channel_id_to_frequency(id)
        if f is None:
            return "ID-0x%x" % (id)
        return "%f" % (f / 1000000.0)

    def get_cc(self, msgq_id):
        if msgq_id is None:
            return None

        if (self.cc_msgq_id is None) or (msgq_id == self.cc_msgq_id):
            self.cc_msgq_id = msgq_id
            if self.debug > 10:
                sys.stderr.write("%s [%s] Assigning control channel to receiver[%d]\n" % (log_ts.get(), self.sysname, msgq_id))

            assert self.cc_list[self.cc_index]
            return self.cc_list[self.cc_index]
        else:
            return None 

    def next_cc(self):
        self.cc_retries = 0
        self.cc_index += 1
        if self.cc_index >= len(self.cc_list):
            self.cc_index = 0

    def release_cc(self, msgq_id):
        if msgq_id is None or self.cc_msgq_id is None:
            return

        if self.cc_msgq_id == msgq_id:
            self.cc_msgq_id = None
            if self.debug > 10:
                sys.stderr.write("%s [%s] Releasing control channel from receiver[%d]\n" % (log_ts.get(), self.sysname, msgq_id))


    def has_cc(self, msgq_id):
        if msgq_id is None or msgq_id != self.cc_msgq_id:
            return False
        else:
            return True

    def valid_cc(self, msgq_id):
        if msgq_id is None or self.cc_msgq_id is None or msgq_id != self.cc_msgq_id:
            return False;
        self.cc_retries = 0
        return True

    def timeout_cc(self, msgq_id):
        if msgq_id is None or self.cc_msgq_id is None or msgq_id != self.cc_msgq_id:
            return False;
        self.cc_retries += 1
        if self.cc_retries >= CC_TIMEOUT_RETRIES:
            self.next_cc()
        return self.get_cc(msgq_id)

    def sync_cc(self):
        self.cc_retries = 0

    def get_nac(self):
        return self.nac

    def set_nac(self, nac):
        if (nac is None) or (nac == 0) or (nac == 0xffff) or ((self.nac !=0) and (nac != self.nac)):
            return False
        self.nac = nac
        return True

    def process_qmsg(self, msg, curr_time):
        s = msg.to_string()
        m_rxid = int(msg.arg1()) >> 1                       # receiver's msgq_id
        m_type = ctypes.c_int16(msg.type() & 0xffff).value  # lower 16 bits is p25 duid
        nac = get_ordinals(s[:2])                           # first two bytes are NAC
        self.set_nac(nac)
        s = s[2:]

        updated = 0
        if m_type == 7:                                     # TSBK
            t = get_ordinals(s)
            updated += self.decode_tsbk(m_rxid, t)

        elif m_type == 12:                                  # MBT
            s1 = s[:10]     # header without crc
            s2 = s[12:]
            header = get_ordinals(s1)
            mbt_data = get_ordinals(s2)

            fmt = (header >> 72 ) & 0x1f
            sap = (header >> 64) & 0x3f
            src = (header >> 32) & 0xffffff
            if fmt != 0x17: # only Extended Format MBT presently supported
                return updated
            opcode = (header >> 16) & 0x3f
            updated += self.decode_mbt_data(m_rxid, opcode, src, header << 16, mbt_data << 32)
            

        elif m_type == 18:                                  # TDMA PDU
            updated += self.decode_tdma_msg(m_rxid, s, curr_time)

        elif m_type == 19:                                  # FDMA LCW
            updated += self.decode_fdma_lcw(m_rxid, s, curr_time)

        updated += self.expire_patches()
        return updated

    def decode_mbt_data(self, m_rxid, opcode, src, header, mbt_data):
        self.cc_timeouts = 0
        self.last_tsbk = time.time()
        self.stats['tsbk_count'] += 1
        updated = 0
        if opcode == 0x0:  # grp voice channel grant
            opts = (header >> 24)   & 0xff   # header octet 8
            ch1  = (mbt_data >> 64) & 0xffff
            ch2  = (mbt_data >> 48) & 0xffff
            ga   = (mbt_data >> 32) & 0xffff
            f = self.channel_id_to_frequency(ch1)
            self.update_voice_frequency(f, tgid=ga, tdma_slot=self.get_tdma_slot(ch1), srcaddr=src, svcopts=opts)
            if f:
                updated += 1
            if self.debug >= 10:
                sys.stderr.write('%s [%d] mbt(0x00) grp_v_ch_grant: opts: 0x%02x ch_tx: %s ch_rx: %s ga: %d sa: %d\n' %(log_ts.get(), m_rxid, opts, self.channel_id_to_string(ch1), self.channel_id_to_string(ch2), ga, src))
        elif opcode == 0x02: # grp regroup voice channel grant
            mfrid  = (header >> 72) & 0xff     # header octet 2
            if mfrid == 0x90:    # MOT_GRG_CN_GRANT_EXP
                ch1  = (mbt_data >> 80) & 0xffff
                ch2  = (mbt_data >> 64) & 0xffff
                sg   = (mbt_data >> 48) & 0xffff
                f = self.channel_id_to_frequency(ch1)
                self.update_voice_frequency(f, tgid=sg, tdma_slot=self.get_tdma_slot(ch1), srcaddr=src)
                if f:
                    updated += 1
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] mbt(0x02) mfid90_grg_cn_grant_exp: ch1: %s ch2: %s sg: %d\n' % (log_ts.get(), m_rxid, self.channel_id_to_string(ch1), self.channel_id_to_string(ch2), sg))
        elif opcode == 0x28:  # grp_aff_rsp
            ta    = src
            mfrid = (header >> 72) & 0xff     # header octet 2
            wacn  = (((header >> 16) & 0xffff) << 4) + ((mbt_data >> 188) & 0xf) 
            syid  = (mbt_data >> 176) & 0xfff
            gid   = (mbt_data >> 160) & 0xffff
            aga   = (mbt_data >> 144) & 0xffff
            ga    = (mbt_data >> 128) & 0xffff
            lg    = (mbt_data >> 127) & 0x1
            gav   = (mbt_data >> 120) & 0x3
            if self.debug >= 10:
                sys.stderr.write('%s [%d] mbt(0x28) grp_aff_rsp: mfrid: 0x%x wacn: 0x%x syid: 0x%x lg: %d gav: %d aga: %d ga: %d ta: %d\n\n' %(log_ts.get(), m_rxid, mfrid, wacn, syid, lg, gav, aga, ga, ta))
            if gav == 0:
                self.affiliate_sgid(wacn, syid, gid, ga, aga, ta, self.last_tsbk)
        elif opcode == 0x2c:  # u_reg_rsp
            mfrid = (header >> 72) & 0xff     # header octet 2
            wacn  = (((header >> 16) & 0xffff) << 4) + ((mbt_data >> 92) & 0xf) 
            syid  = (mbt_data >> 80) & 0xfff
            sid   = (mbt_data >> 56) & 0xffffff
            rv    = (mbt_data >> 48) & 0x3
            if self.debug >= 10:
                sys.stderr.write('%s [%d] mbt(0x2c) u_reg_rsp: mfid: 0x%x rv: %d wacn: 0x%x syid: 0x%x sid: %d sa: %d\n' % (log_ts.get(), m_rxid, mfrid, rv, wacn, syid, sid, src))
            if rv == 0:
                self.register_suid(wacn, syid, sid, src, self.last_tsbk)
        elif opcode == 0x3c:  # adjacent status
            syid = (header >> 48) & 0xfff
            rfid = (header >> 24) & 0xff
            stid = (header >> 16) & 0xff
            ch1  = (mbt_data >> 80) & 0xffff
            ch2  = (mbt_data >> 64) & 0xffff
            f1 = self.channel_id_to_frequency(ch1)
            f2 = self.channel_id_to_frequency(ch2)
            if f1 and f2:
                self.adjacent[f1] = 'rfid: %d stid:%d uplink:%f' % (rfid, stid, f2 / 1000000.0)
                self.adjacent_data[f1] = {'rfid': rfid, 'stid':stid, 'uplink': f2, 'table': None}
            if self.debug >= 10:
                sys.stderr.write('%s [%d] mbt(0x3c) adj_sts_bcst: syid: %x rfid: %x stid: %x ch1: %x ch2: %x f1: %s f2: %s\n' % (log_ts.get(), m_rxid, syid, rfid, stid, ch1, ch2, self.channel_id_to_string(ch1), self.channel_id_to_string(ch2)))
        elif opcode == 0x3b:  # network status
            syid = (header >> 48) & 0xfff
            wacn = (mbt_data >> 76) & 0xfffff
            ch1  = (mbt_data >> 56) & 0xffff
            ch2  = (mbt_data >> 40) & 0xffff
            f1 = self.channel_id_to_frequency(ch1)
            f2 = self.channel_id_to_frequency(ch2)
            if f1 and f2:
                self.ns_syid = syid
                self.ns_wacn = wacn
                self.ns_chan = f1
                self.set_ns_valid()
            if self.debug >= 10:
                sys.stderr.write('%s [%d] mbt(0x3b) net_sts_bcst: sys: %x wacn: %x ch1: %s ch2: %s\n' %(log_ts.get(), m_rxid, syid, wacn, self.channel_id_to_string(ch1), self.channel_id_to_string(ch2)))
        elif opcode == 0x3a:  # rfss status
            syid = (header >> 48) & 0xfff
            rfid = (mbt_data >> 88) & 0xff
            stid = (mbt_data >> 80) & 0xff
            ch1  = (mbt_data >> 64) & 0xffff
            ch2  = (mbt_data >> 48) & 0xffff
            f1 = self.channel_id_to_frequency(ch1)
            f2 = self.channel_id_to_frequency(ch2)
            if f1 and f2:
                self.rfss_syid = syid
                self.rfss_rfid = rfid
                self.rfss_stid = stid
                self.rfss_chan = f1
                self.rfss_txchan = f2
                add_unique_freq(self.cc_list, f1)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] mbt(0x3a) rfss_sts_bcst: sys: %x rfid: %x stid: %x ch1: %s ch2: %s\n' %(log_ts.get(), m_rxid, syid, rfid, stid, self.channel_id_to_string(ch1), self.channel_id_to_string(ch2)))
        elif opcode == 0x3e:  # protection parameter broadcast -> encrypted control channel
            algid = (header >> 16) & 0xff   # header octet 9; header arg is raw_header << 16
            self.encryption_algid = algid
            if self.debug >= 10:
                sys.stderr.write('%s [%d] mbt(0x3e) p_parm_bcst: algid: %x\n' %(log_ts.get(), m_rxid, algid))
        else:
            if self.debug >= 10:
                sys.stderr.write('%s [%d] mbt(0x%02x) unhandled: %x\n' %(log_ts.get(), m_rxid, opcode, mbt_data))
        return updated

    def decode_tsbk(self, m_rxid, tsbk):
        self.cc_timeouts = 0
        self.last_tsbk = time.time()
        self.stats['tsbk_count'] += 1
        updated = 0
        tsbk = tsbk << 16    # for missing crc
        opcode = (tsbk >> 88) & 0x3f
        if opcode == 0x00:   # group voice chan grant
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x90:    # MOT_GRG_ADD_CMD
                sg   = (tsbk >> 64) & 0xffff
                ga1  = (tsbk >> 48) & 0xffff
                ga2  = (tsbk >> 32) & 0xffff
                ga3  = (tsbk >> 16) & 0xffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x00) mfid90_grg_add_cmd: sg: %d ga1: %d ga2: %d ga3: %d\n' % (log_ts.get(), m_rxid, sg, ga1, ga2, ga3))
                self.add_patch(sg, [ga1, ga2, ga3])
            else:
                opts = (tsbk >> 72) & 0xff
                ch   = (tsbk >> 56) & 0xffff
                ga   = (tsbk >> 40) & 0xffff
                sa   = (tsbk >> 16) & 0xffffff
                f = self.channel_id_to_frequency(ch)
                self.update_voice_frequency(f, tgid=ga, tdma_slot=self.get_tdma_slot(ch), srcaddr=sa, svcopts=opts)
                if f:
                    updated += 1
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x00) grp_v_ch_grant: opts: 0x%02x freq: %s ga: %d sa: %d\n' % (log_ts.get(), m_rxid, opts, self.channel_id_to_string(ch), ga, sa))
        elif opcode == 0x01:   # reserved
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x90: #MOT_GRG_DEL_CMD
                sg   = (tsbk >> 64) & 0xffff
                ga1  = (tsbk >> 48) & 0xffff
                ga2  = (tsbk >> 32) & 0xffff
                ga3  = (tsbk >> 16) & 0xffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x01) mfid90_grg_del_cmd: sg: %d ga1: %d ga2: %d ga3: %d\n' % (log_ts.get(), m_rxid, sg, ga1, ga2, ga3))
                self.del_patch(sg, [ga1, ga2, ga3])
        elif opcode == 0x02:   # group voice chan grant update
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x90:
                ch  = (tsbk >> 56) & 0xffff
                sg  = (tsbk >> 40) & 0xffff
                sa  = (tsbk >> 16) & 0xffffff
                f = self.channel_id_to_frequency(ch)
                self.update_voice_frequency(f, tgid=sg, tdma_slot=self.get_tdma_slot(ch), srcaddr=sa)
                if f:
                    updated += 1
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x02) mfid90_grg_ch_grant: freq: %s sg: %d sa: %d\n' % (log_ts.get(), m_rxid, self.channel_id_to_string(ch), sg, sa))
            else:
                ch1  = (tsbk >> 64) & 0xffff
                ga1  = (tsbk >> 48) & 0xffff
                ch2  = (tsbk >> 32) & 0xffff
                ga2  = (tsbk >> 16) & 0xffff
                f1 = self.channel_id_to_frequency(ch1)
                f2 = self.channel_id_to_frequency(ch2)
                self.update_voice_frequency(f1, tgid=ga1, tdma_slot=self.get_tdma_slot(ch1))
                if ga2 != 0 and (ch2, ga2) != (ch1, ga1):  # both pairs may be on one TDMA carrier (AABC-D 4.2.2)
                    self.update_voice_frequency(f2, tgid=ga2, tdma_slot=self.get_tdma_slot(ch2))
                if f1:
                    updated += 1
                if f2:
                    updated += 1
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x02) grp_v_ch_grant_up: ch1: %s ga1: %d ch2: %s ga2: %d\n' %(log_ts.get(), m_rxid, self.channel_id_to_string(ch1), ga1, self.channel_id_to_string(ch2), ga2))
        elif opcode == 0x03:   # group voice chan grant update exp : TIA.102-AABC-B-2005 page 56
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x90: #MOT_GRG_CN_GRANT_UPDT
                ch1  = (tsbk >> 64) & 0xffff
                sg1  = (tsbk >> 48) & 0xffff
                ch2  = (tsbk >> 32) & 0xffff
                sg2  = (tsbk >> 16) & 0xffff
                f1 = self.channel_id_to_frequency(ch1)
                f2 = self.channel_id_to_frequency(ch2)
                self.update_voice_frequency(f1, tgid=sg1, tdma_slot=self.get_tdma_slot(ch1))
                if sg2 != 0 and (ch2, sg2) != (ch1, sg1):  # both pairs may be on one TDMA carrier
                    self.update_voice_frequency(f2, tgid=sg2, tdma_slot=self.get_tdma_slot(ch2))
                if f1:
                    updated += 1
                if f2:
                    updated += 1
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x03) mfid90_grg_ch_grant_up: freq1: %s sg1: %d freq2: %s sg2:%d\n' % (log_ts.get(), m_rxid, self.channel_id_to_string(ch1), sg1, self.channel_id_to_string(ch2), sg2))
            elif mfrid == 0x00:
                opts = (tsbk >> 72) & 0xff
                ch1  = (tsbk >> 48) & 0xffff
                ch2   = (tsbk >> 32) & 0xffff
                ga  = (tsbk >> 16) & 0xffff
                f = self.channel_id_to_frequency(ch1)
                self.update_voice_frequency(f, tgid=ga, tdma_slot=self.get_tdma_slot(ch1), svcopts=opts)
                if f:
                    updated += 1
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x03) grp_v_ch_grant_up_exp: opts: 0x%02x freq-t: %s freq-r: %s ga: %d\n' % (log_ts.get(), m_rxid, opts, self.channel_id_to_string(ch1), self.channel_id_to_string(ch2), ga))
        elif opcode == 0x04:
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x00: # uu_v_ch_grant
                ch = (tsbk >> 64) & 0xffff
                tgt = (tsbk >> 40) & 0xffffff
                sa = (tsbk >> 16) & 0xffffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x04) uu_v_ch_grant: ch: %s tgt: %d sa: %d\n' % (log_ts.get(), m_rxid, self.channel_id_to_string(ch), tgt, sa))
        elif opcode == 0x06:
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x00: # uu_v_ch_grant_updt
                ch = (tsbk >> 64) & 0xffff
                tgt = (tsbk >> 40) & 0xffffff
                sa = (tsbk >> 16) & 0xffffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x06) uu_v_ch_grant_updt: ch: %s tgt: %d sa: %d\n' % (log_ts.get(), m_rxid, self.channel_id_to_string(ch), tgt, sa))
        elif opcode == 0x0b:
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x90: # MFID90 MOT_BSI_GRANT
                bsi = ""
                i = 74
                while (i >= 32):
                    bsi_char = (tsbk >> i) & 0x3f
                    if bsi_char != 0x00:
                        bsi += chr(bsi_char + 43)
                    i -= 6
                ch  = (tsbk >> 16) & 0xffff
                if bsi != "": # Save bsi only if non-null
                    self.callsign = bsi
                    if self.debug >= 10:
                        sys.stderr.write('%s [%d] tsbk(0x0b) mot_bsi_grant: bsi: %s ch: %x(%s)\n' % (log_ts.get(), m_rxid, bsi, ch, self.channel_id_to_string(ch)))
        elif opcode == 0x14: 
            mfrid = (tsbk >> 80) & 0xff
            if mfrid == 0x00: #sn-data_chn_gnt
                so = (tsbk >> 72) & 0xff
                ch_tx = (tsbk >> 56) & 0xffff
                ch_rx = (tsbk >> 40) & 0xffff
                tgt = (tsbk >> 16) & 0xffffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x14) sn-data_chn_gnt: so: %d ch_tx: %s ch_rx: %s tgt: %d\n' % (log_ts.get(), m_rxid, so, self.channel_id_to_string(ch_tx), self.channel_id_to_string(ch_rx), tgt))
        elif opcode == 0x15:
            mfrid = (tsbk >> 80) & 0xff
            if mfrid == 0x00: #sn-data_page_Req
                data_so = (tsbk >> 72) & 0xff
                data_acc_ctrl = (tsbk >> 40) & 0xffff
                tgt = (tsbk >> 16) & 0xffffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x15) sn-data_page_req: data_so: %d data_cc_ctrl: %d tgt: %d\n' % (log_ts.get(), m_rxid, data_so, data_acc_ctrl, tgt))
        elif opcode == 0x16:   # sndcp data ch
            ch1  = (tsbk >> 48) & 0xffff
            ch2  = (tsbk >> 32) & 0xffff
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x16) sndcp_data_ch: ch1: %x ch2: %x\n' % (log_ts.get(), m_rxid, ch1, ch2))
        elif opcode == 0x18:
            mfrid = (tsbk >> 80) & 0xff
            if mfrid == 0x00: #sts_updt
                sts = (tsbk >> 64) & 0xffff
                tgt = (tsbk >> 40) & 0xffffff
                sa = (tsbk >> 16) & 0xffffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x18) sts_updt: sts: 0x%x tgt: 0x%x sa: %d\n' % (log_ts.get(), m_rxid, sts, tgt, sa))
        elif opcode == 0x1f:
            mfrid = (tsbk >> 80) & 0xff
            if mfrid == 0x00: # call_alrt
                ta   = (tsbk >> 40) & 0xffffff
                sa   = (tsbk >> 16) & 0xffffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x1f) call_alrt: ta: %d sa: %d\n' % (log_ts.get(), m_rxid, ta, sa))
        elif opcode == 0x20:
            mfrid = (tsbk >> 80) & 0xff
            if mfrid == 0x00: #ack_rsp_fne
                aiv = (tsbk >> 79) & 0x1
                ex = (tsbk >> 78) & 0x1
                srv_type = (tsbk >> 72) & 0x3f
                tgt = (tsbk >> 16) & 0xffffff
                
                if aiv == 1 and ex == 0:
                    add_info = (tsbk >> 40) & 0xffffff # src addr
                    if self.debug >= 10:
                        sys.stderr.write('%s [%d] tsbk(0x20) ack_rsp_fne: aiv: %d ex: %d srv_type: 0x%x src id: 0x%x tgt: %d\n' % (log_ts.get(), m_rxid, aiv, ex, srv_type, add_info, tgt))
                elif aiv == 1 and ex == 1:
                    wacn_id = (tsbk >> 52) & 0xfffff
                    sysid = (tsbk >> 40) & 0xfff
                    if self.debug >= 10:
                        sys.stderr.write('%s [%d] tsbk(0x20) ack_rsp_fne: aiv: %d ex: %d srv_type: 0x%x wacn id: 0x%x sys id: 0x%x tgt: %d\n' % (log_ts.get(), m_rxid, aiv, ex, srv_type, wacn_id, sysid, tgt))
                else: 
                    add_info = (tsbk >> 40) & 0xffffffff
                    if self.debug >= 10:
                        sys.stderr.write('%s [%d] tsbk(0x20) ack_rsp_fne: aiv: %d ex: %d srv_type: 0x%x add_info: 0x%x tgt: %d\n' % (log_ts.get(), m_rxid, aiv, ex, srv_type, add_info, tgt))		
        elif opcode == 0x21:
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x00: #que_rsp
                aiv = (tsbk >> 79) & 0x1
                srv_type = (tsbk >> 72) & 0x3f
                reason = (tsbk >> 64) & 0xff
                add_info = (tsbk >> 40) & 0xffffff
                tgt = (tsbk >> 16) & 0xffffff

                if aiv == 0:
                    if self.debug >= 10:
                        sys.stderr.write('%s [%d] tsbk(0x21) que_rsp: aiv: %d srv_type: 0x%x reason: 0x%x tgt: %d invalid additional information\n' % (log_ts.get(), m_rxid, aiv, srv_type, reason, tgt))		
                else:
                    opts = (tsbk >> 56) & 0xff
                    ga = (tsbk >> 40) & 0xffff    # unsure which
                    sa = (tsbk >> 40) & 0xffffff  # unsure which
                    if self.debug >= 10:
                        sys.stderr.write('%s [%d] tsbk(0x21) que_rsp: aiv: %d srv_type: 0x%x reason: 0x%x opts: 0x%x ga: %d sa: %d tgt: %d\n' % (log_ts.get(), m_rxid, aiv, srv_type, reason, opts, ga, sa, tgt))
        elif opcode == 0x27:
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x00: # deny_rsp
                aiv = (tsbk >> 79) & 0x1
                srv_type = (tsbk >> 72) & 0x3f
                reason = (tsbk >> 64) & 0xff
                tgt = (tsbk >> 16) & 0xffffff
                
                if aiv == 0:
                    if self.debug >= 10:
                        sys.stderr.write('%s [%d] tsbk(0x27) deny_rsp: aiv: %d srv_type: 0x%x reason: %d tgt: %d invalid additional info\n' % (log_ts.get(), m_rxid, aiv, srv_type, reason, tgt))
                else:
                    so = (tsbk >> 56) & 0xff
                    ga = (tsbk >> 40) & 0xffff    # group service: octets 5-6 (AABC-D 6.2.5)
                    sa = (tsbk >> 40) & 0xffffff  # individual service: octets 4-6
                    if self.debug >= 10:
                        sys.stderr.write('%s [%d] tsbk(0x27) deny_rsp: aiv: %d srv_type: 0x%x reason: %d so: %d ga %d sa %d tgt: %d\n' % (log_ts.get(), m_rxid, aiv, srv_type, reason, so, ga, sa, tgt))
        elif opcode == 0x28:   # grp_aff_rsp
            mfrid  = (tsbk >> 80) & 0xff
            lg     = (tsbk >> 79) & 0x01
            gav    = (tsbk >> 72) & 0x03
            aga    = (tsbk >> 56) & 0xffff
            ga     = (tsbk >> 40) & 0xffff
            ta     = (tsbk >> 16) & 0xffffff
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x28) grp_aff_rsp: mfid: 0x%x gav: %d aga: %d ga: %d ta: %d\n' % (log_ts.get(), m_rxid, mfrid, gav, aga, ga, ta))
            if gav == 0:
                self.affiliate_sgid(self.ns_wacn, self.ns_syid, ga, ga, aga, ta, self.last_tsbk)
        elif opcode == 0x29:   # secondary cc explicit form
            mfrid = (tsbk >> 80) & 0xff
            rfid  = (tsbk >> 72) & 0xff
            stid  = (tsbk >> 64) & 0xff
            ch1   = (tsbk >> 48) & 0xffff
            ch2   = (tsbk >> 24) & 0xffff
            f1 = self.channel_id_to_frequency(ch1)
            if f1:
                self.secondary[ f1 ] = 1
                sorted_freqs = collections.OrderedDict(sorted(self.secondary.items()))
                self.secondary = sorted_freqs
                add_unique_freq(self.cc_list, f1)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x29) sccb_exp: rfid: %x stid: %d ch1: %x(%s) ch2: %x(%s)\n' %(log_ts.get(), m_rxid, rfid, stid, ch1, self.channel_id_to_string(ch1), ch2, self.channel_id_to_string(ch2)))
        elif opcode == 0x2a: 
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x00: # grp_aff_q
                tgt = (tsbk >> 40) & 0xffffff
                sa = (tsbk >> 16) & 0xffffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x2a) grp_aff_q: tgt: %d sa: %d\n' %(log_ts.get(), m_rxid, tgt, sa))
        elif opcode == 0x2b:   # loc_reg_rsp
            mfrid  = (tsbk >> 80) & 0xff
            rv     = (tsbk >> 72) & 0x3
            ga     = (tsbk >> 56) & 0xffff
            rfid   = (tsbk >> 48) & 0xff
            stid   = (tsbk >> 40) & 0xff
            ta     = (tsbk >> 16) & 0xffffff
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x2b) loc_reg_rsp: mfid: 0x%x rv: %d ga: %d rfid: 0x%x stid: 0x%x ta: %d\n' % (log_ts.get(), m_rxid, mfrid, rv, ga, rfid, stid, ta))
            if rv == 0:
                self.affiliate_sgid(self.ns_wacn, self.ns_syid, ga, ga, 0, ta, self.last_tsbk)
        elif opcode == 0x2c:   # u_reg_rsp
            mfrid  = (tsbk >> 80) & 0xff
            rv     = (tsbk >> 76) & 0x3
            syid   = (tsbk >> 64) & 0xfff
            sid    = (tsbk >> 40) & 0xffffff
            sa     = (tsbk >> 16) & 0xffffff
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x2c) u_reg_rsp: mfid: 0x%x rv: %d syid: 0x%x sid: %d sa: %d\n' % (log_ts.get(), m_rxid, mfrid, rv, syid, sid, sa))
            if rv == 0:
                self.register_suid(self.ns_wacn, syid, sid, sa, self.last_tsbk)
        elif opcode == 0x2d:
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0x00: # u_reg_cmd
                tgt = (tsbk >> 40) & 0xffffff
                sa = (tsbk >> 16) & 0xffffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x2d) u_reg_cmd: mfid: 0x%x tgt: %d sa %d\n' % (log_ts.get(), m_rxid, mfrid, tgt, sa))
        elif opcode == 0x2f:   # u_de_reg_ack
            mfrid  = (tsbk >> 80) & 0xff
            wacn   = (tsbk >> 52) & 0xfffff
            syid   = (tsbk >> 40) & 0xfff
            sid    = (tsbk >> 16) & 0xffffff
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x2f) u_de_reg_ack: mfid: 0x%x wacn: 0x%x syid: 0x%x sid: %d\n' % (log_ts.get(), m_rxid, mfrid, wacn, syid, sid))
            self.deregister_suid(wacn, syid, sid)
        elif opcode == 0x30:
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0xA4:  # GRG_EXENC_CMD
                grg_t   = (tsbk >> 79) & 0x1
                grg_g   = (tsbk >> 78) & 0x1
                grg_a   = (tsbk >> 77) & 0x1
                grg_ssn = (tsbk >> 72) & 0x1f # TODO: SSN should be stored and checked
                sg      = (tsbk >> 56) & 0xffff
                keyid   = (tsbk >> 40) & 0xffff
                rta     = (tsbk >> 16) & 0xffffff
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x30) grg_exenc_cmd: grg_t: %d grg_g: %d, grg_a: %d, grg_ssn: %d, sg: %d, keyid: %d, rta: %d\n' % (log_ts.get(), m_rxid, grg_t, grg_g, grg_a, grg_ssn, sg, keyid, rta))
                if grg_a == 1: # Activate
                    if grg_g == 1: # Group request
                        algid = (rta >> 16) & 0xff
                        ga    =  rta        & 0xffff
                        self.add_patch(sg, [ga])
                    else:          # Unit request (currently unhandled)
                        pass
                else:          # Deactivate
                    if grg_g == 1: # Group request
                        algid = (rta >> 16) & 0xff
                        ga    =  rta        & 0xffff
                        self.del_patch(sg, [sg])
                    else:          # Unit request (currently unhandled)
                        pass
            elif mfrid == 0:   # TDMA_SYNC_BCST
                us    = (tsbk >> 66) & 0x1     # system time not locked to external reference
                mm    = (tsbk >> 65) & 0x1     # microslot-to-minute rollover unlocked
                mc    = (tsbk >> 63) & 0x3     # leap second correction, 2.5ms units
                vl    = (tsbk >> 62) & 0x1     # local time offset valid
                lto   = (tsbk >> 56) & 0x3f    # sign, 4 bits hours, half-hour bit
                year  = (tsbk >> 49) & 0x7f
                month = (tsbk >> 45) & 0xf
                day   = (tsbk >> 40) & 0x1f
                hour  = (tsbk >> 35) & 0x1f
                mins  = (tsbk >> 29) & 0x3f
                mslot = (tsbk >> 16) & 0x1fff  # microslots since the minute, 7.5ms each
                lto_min = ((lto >> 1) & 0xf) * 60 + (lto & 0x1) * 30
                if (lto >> 5) & 1:
                    lto_min = -lto_min
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x30) tdma_sync_bcst: us: %d mm: %d mc: %d vl: %d lto_min: %d time: %04d-%02d-%02d %02d:%02d:%06.3f\n' % (log_ts.get(), m_rxid, us, mm, mc, vl, lto_min, 2000 + year, month, day, hour, mins, mslot * 0.0075))
        elif opcode == 0x34:   # iden_up vhf uhf
            iden = (tsbk >> 76) & 0xf
            bwvu = (tsbk >> 72) & 0xf
            toff0 = (tsbk >> 58) & 0x3fff
            spac = (tsbk >> 48) & 0x3ff
            freq = (tsbk >> 16) & 0xffffffff
            toff_sign = (toff0 >> 13) & 1
            toff = toff0 & 0x1fff
            if toff_sign == 0:
                toff = 0 - toff
            txt = ["mob Tx-", "mob Tx+"]
            self.freq_table[iden] = {}
            self.freq_table[iden]['offset'] = toff * spac * 125
            self.freq_table[iden]['step'] = spac * 125
            self.freq_table[iden]['frequency'] = freq * 5
            self.freq_table[iden]['bw'] = bwvu   # 0x04 = 6.25 kHz, 0x05 = 12.5 kHz (TIA-102.AABC-B 6.2.29)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x34) iden_up_vu: id: %d toff: %f spac: %f freq: %f bw: %x [%s]\n' % (log_ts.get(), m_rxid, iden, toff * spac * 0.125 * 1e-3, spac * 0.125, freq * 0.000005, bwvu, txt[toff_sign]))
        elif opcode == 0x33:   # iden_up_tdma
            mfrid  = (tsbk >> 80) & 0xff
            if mfrid == 0:
                iden = (tsbk >> 76) & 0xf
                channel_type = (tsbk >> 72) & 0xf
                toff0 = (tsbk >> 58) & 0x3fff
                spac = (tsbk >> 48) & 0x3ff
                toff_sign = (toff0 >> 13) & 1
                toff = toff0 & 0x1fff
                if toff_sign == 0:
                    toff = 0 - toff
                f1   = (tsbk >> 16) & 0xffffffff
                slots_per_carrier = [1,1,1,2,4,2,2,2,2,2,2,2,2,2,2,2] # values above 5 are reserved and not valid
                self.freq_table[iden] = {}
                self.freq_table[iden]['offset'] = toff * spac * 125
                self.freq_table[iden]['step'] = spac * 125
                self.freq_table[iden]['frequency'] = f1 * 5
                self.freq_table[iden]['tdma'] = slots_per_carrier[channel_type]
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tsbk(0x33) iden_up_tdma: id: %d freq: %f toff: %f spac: %f slots/carrier: %d\n' % (log_ts.get(), m_rxid, iden, self.freq_table[iden]['frequency']/1e6, self.freq_table[iden]['offset']/1e6, self.freq_table[iden]['step']/1e3, self.freq_table[iden]['tdma']))
        elif opcode == 0x3d:   # iden_up
            iden = (tsbk >> 76) & 0xf
            bw   = (tsbk >> 67) & 0x1ff
            toff0 = (tsbk >> 58) & 0x1ff
            spac = (tsbk >> 48) & 0x3ff
            freq = (tsbk >> 16) & 0xffffffff
            toff_sign = (toff0 >> 8) & 1
            toff = toff0 & 0xff
            if toff_sign == 0:
                toff = 0 - toff
            txt = ["mob xmit < recv", "mob xmit > recv"]
            self.freq_table[iden] = {}
            self.freq_table[iden]['offset'] = toff * 250000
            self.freq_table[iden]['step'] = spac * 125
            self.freq_table[iden]['frequency'] = freq * 5
            self.freq_table[iden]['bw'] = bw   # channel bandwidth (TIA-102.AABC-B 6.2.9, 125 Hz units)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x3d) iden_up id: %d toff: %f spac: %f freq: %f bw: %x\n' % (log_ts.get(), m_rxid, iden, toff * 0.25, spac * 0.125, freq * 0.000005, bw))
        elif opcode == 0x3a:   # rfss status
            syid = (tsbk >> 56) & 0xfff
            rfid = (tsbk >> 48) & 0xff
            stid = (tsbk >> 40) & 0xff
            chan = (tsbk >> 24) & 0xffff
            net  = (tsbk >> 68) & 0x1   # 'A' bit (octet 3): 1 = active RFSS network connection
            lra  = (tsbk >> 72) & 0xff  # Location Registration Area (octet 2)
            f1 = self.channel_id_to_frequency(chan)
            if f1:
                self.rfss_syid = syid
                self.rfss_rfid = rfid
                self.rfss_stid = stid
                self.rfss_chan = f1
                self.rfss_txchan = f1 + self.freq_table[chan >> 12]['offset']
                self.rfss_network_active = net
                self.rfss_lra = lra
                add_unique_freq(self.cc_list, f1)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x3a) rfss_sts_bcst: syid: %x rfid: %x stid: %d A: %d ch1: %x(%s)\n' %(log_ts.get(), m_rxid, syid, rfid, stid, net, chan, self.channel_id_to_string(chan)))
        elif opcode == 0x39:   # secondary cc
            mfrid = (tsbk >> 80) & 0xff
            rfid  = (tsbk >> 72) & 0xff
            stid  = (tsbk >> 64) & 0xff
            ch1   = (tsbk >> 48) & 0xffff
            ch2   = (tsbk >> 24) & 0xffff
            f1 = self.channel_id_to_frequency(ch1)
            f2 = self.channel_id_to_frequency(ch2)
            if f1 and f2:
                self.secondary[ f1 ] = 1
                self.secondary[ f2 ] = 1
                sorted_freqs = collections.OrderedDict(sorted(self.secondary.items()))
                self.secondary = sorted_freqs
                add_unique_freq(self.cc_list, f1)
                add_unique_freq(self.cc_list, f2)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x39) sccb: rfid: %x stid: %d ch1: %x(%s) ch2: %x(%s)\n' %(log_ts.get(), m_rxid, rfid, stid, ch1, self.channel_id_to_string(ch1), ch2, self.channel_id_to_string(ch2)))
        elif opcode == 0x3b:   # network status
            wacn = (tsbk >> 52) & 0xfffff
            syid = (tsbk >> 40) & 0xfff
            ch1  = (tsbk >> 24) & 0xffff
            lra  = (tsbk >> 72) & 0xff  # Location Registration Area (octet 2)
            f1 = self.channel_id_to_frequency(ch1)
            if f1:
                self.ns_syid = syid
                self.ns_wacn = wacn
                self.ns_chan = f1
                self.set_ns_valid()
                self.rfss_lra = lra
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x3b) net_sts_bcst: wacn: %x syid: %x lra: %x ch1: %x(%s)\n' %(log_ts.get(), m_rxid, wacn, syid, lra, ch1, self.channel_id_to_string(ch1)))
        elif opcode == 0x3c:   # adjacent status
            rfid = (tsbk >> 48) & 0xff
            stid = (tsbk >> 40) & 0xff
            ch1  = (tsbk >> 24) & 0xffff
            cfva = (tsbk >> 68) & 0xf   # octet-3 signaling: C(onventional) F(ailure) V(alid) A(ctive net)
            lra  = (tsbk >> 72) & 0xff  # Location Registration Area (octet 2)
            table = (ch1 >> 12) & 0xf
            f1 = self.channel_id_to_frequency(ch1)
            if f1 and table in self.freq_table:
                self.adjacent[f1] = 'rfid: %d stid:%d uplink:%f tbl:%d' % (rfid, stid, (f1 + self.freq_table[table]['offset']) / 1000000.0, table)
                self.adjacent_data[f1] = {'rfid': rfid, 'stid':stid, 'uplink': f1 + self.freq_table[table]['offset'], 'table': table, 'lra': lra,
                                          'conventional': (cfva >> 3) & 1, 'failure': (cfva >> 2) & 1, 'valid': (cfva >> 1) & 1, 'active': cfva & 1}
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x3c) adj_sts_bcst: rfid: %x stid: %d C: %d F: %d V: %d A: %d ch1: %x(%s)\n' %(log_ts.get(), m_rxid, rfid, stid, (cfva >> 3) & 1, (cfva >> 2) & 1, (cfva >> 1) & 1, cfva & 1, ch1, self.channel_id_to_string(ch1)))
                if table in self.freq_table:
                    sys.stderr.write('%s [%d] tsbk(0x3c) adj_sts_bcst: base freq: %s step: %s\n' % (log_ts.get(), m_rxid, self.freq_table[table]['frequency'] , self.freq_table[table]['step'] ))
        elif opcode == 0x38:   # system service broadcast
            svc_avail = (tsbk >> 48) & 0xffffff  # services available (octets 3-5)
            svc_supp  = (tsbk >> 24) & 0xffffff  # services supported (octets 6-8)
            prio      = (tsbk >> 16) & 0xff       # request priority level (octet 9)
            self.sys_service_class = svc_avail
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x38) sys_srv_bcst: avail: %06x supp: %06x prio: %d\n' % (log_ts.get(), m_rxid, svc_avail, svc_supp, prio))
        elif opcode == 0x35:   # time and date announcement
            vl  = (tsbk >> 77) & 0x1    # VL: local time offset field valid (octet 2 bit 5)
            raw = (tsbk >> 64) & 0xfff  # 12-bit local time offset, msb = subtract-from-UTC
            if vl:
                self.utc_offset_min = -(raw & 0x7ff) if (raw >> 11) & 1 else (raw & 0x7ff)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x35) time_date_ann: vl: %d utc_offset_min: %s\n' % (log_ts.get(), m_rxid, vl, self.utc_offset_min))
        else:
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tsbk(0x%02x) unhandled: 0x%024x\n' % (log_ts.get(), m_rxid, opcode, tsbk))
        return updated

    def decode_tdma_ptt(self, m_rxid, msg, curr_time):
        self.last_tsbk = time.time()
        self.stats['tsbk_count'] += 1
        mi    = get_ordinals(msg[0:9])
        algid = get_ordinals(msg[9:10])
        keyid = get_ordinals(msg[10:12])
        sa    = get_ordinals(msg[12:15])
        ga    = get_ordinals(msg[15:17])
        if self.debug >= 10:
            sys.stderr.write('%s [%d] mac_ptt: mi: %018x algid: %02x keyid:%04x ga: %d sa: %d\n' % (log_ts.get(), m_rxid, mi, algid, keyid, ga, sa))
        return self.update_talkgroup_srcaddr(curr_time, ga, sa)

    def decode_tdma_endptt(self, m_rxid, msg, curr_time):
        self.last_tsbk = time.time()
        self.stats['tsbk_count'] += 1
        mi    = get_ordinals(msg[0:9])
        sa    = get_ordinals(msg[12:15])
        ga    = get_ordinals(msg[15:17])
        if self.debug >= 10:
            sys.stderr.write('%s [%d] mac_end_ptt: ga: %d sa: %d\n' % (log_ts.get(), m_rxid, ga, sa))
        return self.update_talkgroup_srcaddr(curr_time, ga, sa)

    def decode_tdma_msg(self, m_rxid, msg, curr_time):
        updated = 0
        self.cc_timeouts = 0
        self.last_tsbk = time.time()
        self.stats['tsbk_count'] += 1
        mfid = 0
        op = get_ordinals(msg[:1])
        b1b2 = (op >> 6) & 0x3
        if b1b2 == 2:    # Manufacturer-specific opcode has MFID in second octet
            mfid = get_ordinals(msg[1:2])

        # Opcode specific handlers
        if op == 0x01:   # Group Voice Channel User Abbreviated
            opts = get_ordinals(msg[1:2])
            ga   = get_ordinals(msg[2:4])
            sa   = get_ordinals(msg[4:7])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x01) grp_v_ch_usr: opts: 0x%02x ga: %d sa: %d\n' % (log_ts.get(), m_rxid, opts, ga, sa))
            updated += self.update_talkgroup_srcaddr(curr_time, ga, sa, svcopts=opts)
        elif op == 0x05: # Group Voice Channel Grant Update Multiple - Implicit
            opt1 = get_ordinals(msg[1:2])
            ch1  = get_ordinals(msg[2:4])
            ga1  = get_ordinals(msg[4:6])
            opt2 = get_ordinals(msg[6:7])
            ch2  = get_ordinals(msg[7:9])
            ga2  = get_ordinals(msg[9:11])
            opt3 = get_ordinals(msg[11:12])
            ch3  = get_ordinals(msg[12:14])
            ga3  = get_ordinals(msg[14:16])
            f1 = self.channel_id_to_frequency(ch1)
            f2 = self.channel_id_to_frequency(ch2)
            f3 = self.channel_id_to_frequency(ch3)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x05) grp_v_ch_grant_up: opt1: 0x%02x f1: %s ga1: %d opt2: 0x%02x f2: %s ga2: %d opt3: 0x%02x f3: %s ga3: %d\n' % (log_ts.get(), m_rxid, opt1, self.channel_id_to_string(ch1), ga1, opt2, self.channel_id_to_string(ch2), ga2, opt3, self.channel_id_to_string(ch3), ga3))
            self.update_voice_frequency(f1, tgid=ga1, tdma_slot=self.get_tdma_slot(ch1), svcopts=opt1)
            self.update_voice_frequency(f2, tgid=ga2, tdma_slot=self.get_tdma_slot(ch2), svcopts=opt2)
            self.update_voice_frequency(f3, tgid=ga3, tdma_slot=self.get_tdma_slot(ch3), svcopts=opt3)
            if f1 or f2 or f3:
                updated += 1
        elif op == 0x05 and mfid == 0x90: # MFID90 MAC_MOT_BSI
            bsi = ""
            i = 48
            char_ord = get_ordinals(msg[3:9])
            bsi = ""
            i = 42
            while (i >= 0):
                bsi_char = (char_ord >> i) & 0x3f
                if bsi_char != 0x00:
                    bsi += chr(bsi_char + 43)
                i -= 6
            if self.debug >= 10 and bsi != "": # suppress NULL BSI
                sys.stderr.write('%s [%d] tdma(0x05) mac_mot_bsi: bsi: %s\n' % (log_ts.get(), m_rxid, bsi))
        elif op == 0x21: # Group Voice Channel User - Extended
            opts = get_ordinals(msg[1:2])
            ga   = get_ordinals(msg[2:4])
            sa   = get_ordinals(msg[4:7])
            suid = get_ordinals(msg[7:14])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x21) grp_v_ch_usr: opts: 0x%02x ga: %d sa: %d: suid: %d\n' % (log_ts.get(), m_rxid, opts, ga, sa, suid))
            updated += self.update_talkgroup_srcaddr(curr_time, ga, sa, svcopts=opts)
        elif op == 0x25: # Group Voice Channel Grant Update Multiple - Explicit
            opt1 = get_ordinals(msg[1:2])
            ch1t = get_ordinals(msg[2:4])
            ch1r = get_ordinals(msg[4:6])
            ga1  = get_ordinals(msg[6:8])
            opt2 = get_ordinals(msg[8:9])
            ch2t = get_ordinals(msg[9:11])
            ch2r = get_ordinals(msg[11:13])
            ga2  = get_ordinals(msg[13:15])
            f1   = self.channel_id_to_frequency(ch1t)
            f2   = self.channel_id_to_frequency(ch2t)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x25) grp_v_ch_grant_up: opt1: 0x%02x f1-t: %s f1-r: %s ga1: %d opt2: 0x%02x f2-t: %s f2-r: %s ga2: %d\n' % (log_ts.get(), m_rxid, opt1, self.channel_id_to_string(ch1t), self.channel_id_to_string(ch1r), ga1, opt2, self.channel_id_to_string(ch2t), self.channel_id_to_string(ch2r), ga2))
            self.update_voice_frequency(f1, tgid=ga1, tdma_slot=self.get_tdma_slot(ch1t), svcopts=opt1)
            self.update_voice_frequency(f2, tgid=ga2, tdma_slot=self.get_tdma_slot(ch2t), svcopts=opt2)
            if f1 or f2:
                updated += 1
        elif op == 0x30: # Power Control Signal Quality
            ta     = get_ordinals(msg[1:4])
            rf_ber = get_ordinals(msg[4:5])  
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x30) pwr_ctl_sig_qual: ta: %d rf: 0x%x: ber: 0x%x\n' % (log_ts.get(), m_rxid, ta, ((rf_ber >> 4) & 0xf), (rf_ber & 0xf)))
        elif op == 0x31: # MAC_Release (subscriber call pre-emption)
            uf = (get_ordinals(msg[1:2]) >> 7) & 0x1
            ca = (get_ordinals(msg[1:2]) >> 6) & 0x1
            sa = get_ordinals(msg[2:5])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x31) MAC_Release: uf: %d ca: %d sa: %d\n' % (log_ts.get(), m_rxid, uf, ca, sa))
        elif op == 0x40: # Group Voice Grant Implicit
            opts = get_ordinals(msg[1:2])
            ch   = get_ordinals(msg[2:4])
            ga   = get_ordinals(msg[4:6])
            sa   = get_ordinals(msg[6:9])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x40) grp_v_ch_grant: opts: 0x%02x ch: %s ga: %d sa: %d\n' % (log_ts.get(), m_rxid, opts, self.channel_id_to_string(ch), ga, sa))
            f = self.channel_id_to_frequency(ch)
            self.update_voice_frequency(f, tgid=ga, tdma_slot=self.get_tdma_slot(ch), srcaddr=sa, svcopts=opts)
            if f:
                updated += 1
        elif op == 0x42: # Group Voice Channel Grant Update Implicit
            ch1  = get_ordinals(msg[1:3])
            ga1  = get_ordinals(msg[3:5])
            ch2  = get_ordinals(msg[5:7])
            ga2  = get_ordinals(msg[7:9])
            f1   = self.channel_id_to_frequency(ch1)
            f2   = self.channel_id_to_frequency(ch2)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x42) grp_v_ch_grant_up: f1: %s ga1: %d f2: %s ga2: %d\n' % (log_ts.get(), m_rxid, self.channel_id_to_string(ch1), ga1, self.channel_id_to_string(ch2), ga2))
            self.update_voice_frequency(f1, tgid=ga1, tdma_slot=self.get_tdma_slot(ch1))
            self.update_voice_frequency(f2, tgid=ga2, tdma_slot=self.get_tdma_slot(ch2))
            if f1 or f2:
                updated += 1
        elif op == 0x80 and mfid == 0x90: # MFID90 Group Regroup Voice Channel User Abbreviated
            sg = get_ordinals(msg[3:5])
            sa = get_ordinals(msg[5:8])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x80) mfid90 grp_regrp_v_ch_usr: sg: %d sa: %d\n' % (log_ts.get(), m_rxid, sg, sa))
            updated += self.update_talkgroup_srcaddr(curr_time, sg, sa)
        elif op == 0x81 and mfid == 0x90: # MFID90 Group Regroup Add Command
            wg_len = (get_ordinals(msg[2:3]) & 0x3f)
            wg_list = []
            sg = get_ordinals(msg[3:5])
            i = 5
            while i < wg_len:
                wg = get_ordinals(msg[i:i+2])
                if wg not in wg_list:
                    wg_list.append(wg)
                i += 2
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x81) mfid90 grp_regrp_add: sg: %d wg_list: %s\n' % (log_ts.get(), m_rxid, sg, wg_list))
            self.add_patch(sg, wg_list)
        elif op == 0x83 and mfid == 0x90: # MFID90 Group Regroup Voice Channel Update
            sg = get_ordinals(msg[3:5])
            ch = get_ordinals(msg[5:7])
            f = self.channel_id_to_frequency(ch)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x83) grp_regrp_v_ch_up freq: %s sg: %d\n' %(log_ts.get(), m_rxid, self.channel_id_to_string(ch), sg))
            self.update_voice_frequency(f, tgid=sg, tdma_slot=self.get_tdma_slot(ch))
            if f:
                updated += 1
        elif op == 0x89 and mfid == 0x90: # MFID90 Group Regroup Delete Command
            wg_len = (get_ordinals(msg[2:3]) & 0x3f)
            wg_list = []
            sg = get_ordinals(msg[3:5])
            i = 5
            while i < wg_len:
                wg = get_ordinals(msg[i:i+2])
                if wg not in wg_list:
                    wg_list.append(wg)
                i += 2
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0x89) mfid90 grp_regrp_del: sg: %d wg_list: %s\n' % (log_ts.get(), m_rxid, sg, wg_list))
            self.del_patch(sg, wg_list)
        elif op == 0x91 and mfid == 0x90: # MFID90 Talker Alias Header
            ta_len =  get_ordinals(msg[5:6])
            bn     =  get_ordinals(msg[7:8])
            sn     = (get_ordinals(msg[8:9]) >> 4) & 0xf
            if self.debug >= 1:
                m_data = get_ordinals(msg)
                sys.stderr.write('%s [%d] tdma(0x%02x) mfid90 talker_alias_header: sn: %x, bn: %d ta_len %d msg_data: 0x%x\n' % (log_ts.get(), m_rxid, op, sn, bn, ta_len, m_data))
            if bn == 0:
                alias_hdr = get_ordinals(msg[0:2] + msg[3:7] + bytes((0x00, 0x00)) + msg[8:17])  # convert header from TDMA to FDMA (LCW) format
                self.rx_ctl.receivers[m_rxid]['rx_rcvr'].rx_mot_talker_alias_header(sn, bn, ta_len, alias_hdr)
        elif op == 0x95 and mfid == 0x90: # MFID90 Talker Alias Block
            bn     =  get_ordinals(msg[3:4])
            sn     = (get_ordinals(msg[4:5]) >> 4) & 0xf
            if self.debug >= 1:
                m_data = get_ordinals(msg)
                sys.stderr.write('%s [%d] tdma(0x%02x) mfid90 talker_alias_block: sn: %x, bn: %d msg_data: 0x%x\n' % (log_ts.get(), m_rxid, op, sn, bn, m_data))
            if bn > 0:
                alias_block = get_ordinals(msg[4:17]) & 0x0fffffffffffffffffffffffff
                self.rx_ctl.receivers[m_rxid]['rx_rcvr'].rx_mot_talker_alias_block(sn, bn, 100, alias_block)
        elif op == 0xa0 and mfid == 0x90: # MFID90 Group Regroup Voice Channel User Extended
            sg    = get_ordinals(msg[4:6])
            sa    = get_ordinals(msg[6:9])
            ssuid = get_ordinals(msg[9:16])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xa0) mfid90 grp_regrp_v_ch_usr: sg: %d sa: %d, ssuid: %d\n' % (log_ts.get(), m_rxid, sg, sa, ssuid))
            updated += self.update_talkgroup_srcaddr(curr_time, sg, sa)
        elif op == 0xa3 and mfid == 0x90: # MFID90 Group Regroup Channel Grant Implicit
            ch = get_ordinals(msg[4:6])
            sg = get_ordinals(msg[6:8])
            sa = get_ordinals(msg[8:11])
            f = self.channel_id_to_frequency(ch)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xa3) grp_regrp_v_ch_grant freq: %s sg: %d sa: %d\n' %(log_ts.get(), m_rxid, self.channel_id_to_string(ch), sg, sa))
            self.update_voice_frequency(f, tgid=sg, tdma_slot=self.get_tdma_slot(ch), srcaddr=sa)
            if f:
                updated += 1
        elif op == 0xa4 and mfid == 0x90: # MFID90 Group Regroup Channel Grant Explicit
            ch1 = get_ordinals(msg[4:6])
            ch2 = get_ordinals(msg[6:8])
            sg = get_ordinals(msg[8:10])
            sa = get_ordinals(msg[10:13])
            f = self.channel_id_to_frequency(ch1)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xa4) grp_regrp_v_ch_grant freq-t: %s freq-r: %s sg: %d sa: %d\n' %(log_ts.get(), m_rxid, self.channel_id_to_string(ch1), self.channel_id_to_string(ch2), sg, sa))
            self.update_voice_frequency(f, tgid=sg, tdma_slot=self.get_tdma_slot(ch1), srcaddr=sa)
            if f:
                updated += 1
        elif op == 0xa5 and mfid == 0x90: # MFID90 Group Regroup Channel Update
            sg1 = get_ordinals(msg[5:7])
            sg2 = get_ordinals(msg[9:11])
            ch1 = get_ordinals(msg[3:5])
            ch2 = get_ordinals(msg[7:9])
            f1 = self.channel_id_to_frequency(ch1)
            f2 = self.channel_id_to_frequency(ch2)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xa5) grp_regrp_ch_up f1: %s sg1: %d f2: %s sg2: %d\n' %(log_ts.get(), m_rxid, self.channel_id_to_string(ch1), sg1, self.channel_id_to_string(ch2), sg2))
            self.update_voice_frequency(f1, tgid=sg1, tdma_slot=self.get_tdma_slot(ch1))
            self.update_voice_frequency(f2, tgid=sg2, tdma_slot=self.get_tdma_slot(ch2))
            if f1 or f2:
                updated += 1
        elif op == 0xb0 and mfid == 0xa4: # MFIDA4 Group Regroup Explicit Encryption Command
            grg_len = get_ordinals(msg[2:3]) & 0x3f
            grg_opt = (get_ordinals(msg[3:4]) >> 5) & 0x07
            grg_ssn = get_ordinals(msg[3:4]) & 0x1f
            if (grg_opt & 0x2): # Group Address
                sg    = get_ordinals(msg[4:6])
                keyid = get_ordinals(msg[6:8])
                algid = get_ordinals(msg[8:9])
                wglst = []
                i = 9
                while i <= grg_len:
                    wg = get_ordinals(msg[i:i+2])
                    if wg:
                        wglst.append(wg)
                    i += 2
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] tdma(0xb0) grg_regrp_exenc_cmd: grg_opt: %d grg_ssn: %d sg: %d keyid: %x algid: %x wgids: %s\n' % (log_ts.get(), m_rxid, grg_opt, grg_ssn, sg, keyid, algid, wglst))
                if (grg_opt & 0x1): # Activate
                    self.add_patch(sg, wglst)
                else:               # Deactivate
                    self.del_patch(sg, wglst)
            else:               # Individual Address (not currently supported)
                pass
        elif op == 0xc0: # Group Voice Channel Grant Explicit
            opts = get_ordinals(msg[1:2])
            ch1t = get_ordinals(msg[2:4])
            ch1r = get_ordinals(msg[4:6])
            ga   = get_ordinals(msg[6:8])
            sa   = get_ordinals(msg[8:11])
            f    = self.channel_id_to_frequency(ch1t)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xc0) grp_v_ch_grant: opts: 0x%02x freq-t: %s freq-r: %s ga: %d sa: %d\n' % (log_ts.get(), m_rxid, opts, self.channel_id_to_string(ch1t), self.channel_id_to_string(ch1r), ga, sa))
            self.update_voice_frequency(f, tgid=ga, tdma_slot=self.get_tdma_slot(ch1t), srcaddr=sa, svcopts=opts)
            if f:
                updated += 1
        elif op == 0xc3: # Group Voice Channel Grant Update Explicit
            opts = get_ordinals(msg[1:2])
            ch1t = get_ordinals(msg[2:4])
            ch1r = get_ordinals(msg[4:6])
            ga   = get_ordinals(msg[6:8])
            f    = self.channel_id_to_frequency(ch1t)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xc3) grp_v_ch_grant_up: opts: 0x%02x freq-t: %s freq-r: %s ga: %d\n' % (log_ts.get(), m_rxid, opts, self.channel_id_to_string(ch1t), self.channel_id_to_string(ch1r), ga))
            self.update_voice_frequency(f, tgid=ga, tdma_slot=self.get_tdma_slot(ch1t), svcopts=opts)
            if f:
                updated += 1
        elif op == 0xe9: # Secondary Control Channel Broadcast Explicit
            rfid = get_ordinals(msg[1:2])
            stid = get_ordinals(msg[2:3])
            ch_t = get_ordinals(msg[3:5])
            ch_r = get_ordinals(msg[5:7])
            f    = self.channel_id_to_frequency(ch_t)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xe9) sccb: rfid: %x stid: %x freq-t: %s freq-r: %s\n' % (log_ts.get(), m_rxid, rfid, stid, self.channel_id_to_string(ch_t), self.channel_id_to_string(ch_r)))
            if f:
                self.secondary[ f ] = 1
                sorted_freqs = collections.OrderedDict(sorted(self.secondary.items()))
                self.secondary = sorted_freqs
                add_unique_freq(self.cc_list, f)
        elif op == 0xf3: # Identifier Update for TDMA Extended
            iden    = (get_ordinals(msg[2:3]) >> 4) & 0xf
            ch_type =  get_ordinals(msg[2:3]) & 0xf
            tx_off  = (get_ordinals(msg[3:5]) >> 2) & 0x3fff
            tx_off  = (0 - tx_off) if ((tx_off >> 13) & 0x1) else tx_off
            ch_spac =  get_ordinals(msg[4:6]) & 0x3ff
            base_f  =  get_ordinals(msg[6:10])
            wacn_id = (get_ordinals(msg[10:13]) >> 4) & 0xfffff
            sys_id  =  get_ordinals(msg[13:14]) & 0xfff
            slots_per_carrier = [1,1,1,2,4,2,2,2,2,2,2,2,2,2,2,2] # values above 5 are reserved and not valid
            self.freq_table[iden] = {}
            self.freq_table[iden]['offset'] = tx_off * ch_spac * 125
            self.freq_table[iden]['step'] = ch_spac * 125
            self.freq_table[iden]['frequency'] = base_f * 5
            self.freq_table[iden]['tdma'] = slots_per_carrier[ch_type]
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xf3) iden_up_tdma: id: %d base_f: %f offset: %f spacing: %d slots/carrier %d\n' % (log_ts.get(), m_rxid, iden, base_f/1e6, tx_off/1e6, ch_spac/1e3, slots_per_carrier[ch_type]))
        elif op == 0xfa: # RFSS Status Broadcast Explicit
            syid = get_ordinals(msg[2:4]) & 0xfff
            rfid = get_ordinals(msg[4:5])
            stid = get_ordinals(msg[5:6])
            ch_t = get_ordinals(msg[6:8])
            ch_r = get_ordinals(msg[8:10])
            f    = self.channel_id_to_frequency(ch_t)
            if f:
                self.rfss_syid = syid
                self.rfss_rfid = rfid
                self.rfss_stid = stid
                self.rfss_chan = f
                self.rfss_txchan = f + self.freq_table[ch_t >> 12]['offset']
                add_unique_freq(self.cc_list, f)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xfa) rfss_sts_bcst: syid: %x rfid: %x stid: %x ch %x(%s)\n' % (log_ts.get(), m_rxid, syid, rfid, stid, ch_t, self.channel_id_to_string(ch_t)))
        elif op == 0xfb: # Network Status Broadcast Explicit
            wacn = (get_ordinals(msg[2:5]) >> 4) & 0xfffff
            syid =  get_ordinals(msg[4:6]) & 0xfff
            ch_t = get_ordinals(msg[6:8])
            ch_r = get_ordinals(msg[8:10])
            f    = self.channel_id_to_frequency(ch_t)
            if f:
                self.ns_syid = syid
                self.ns_wacn = wacn
                self.ns_chan = f
                self.set_ns_valid()
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xfb) net_sts_bcst: wacn: %x syid: %x ch %x(%s)\n' % (log_ts.get(), m_rxid, wacn, syid, ch_t, self.channel_id_to_string(ch_t)))
        elif op == 0xfc: # Adjacent Status Broadcast Explicit
            syid  = get_ordinals(msg[2:4]) & 0xfff
            rfid  = get_ordinals(msg[4:5])
            stid  = get_ordinals(msg[5:6])
            ch_t  = get_ordinals(msg[6:8])
            ch_r  = get_ordinals(msg[8:10])
            table = (ch_t >> 12) & 0xf
            f     = self.channel_id_to_frequency(ch_t)
            if f and table in self.freq_table:
                self.adjacent[f] = 'rfid: %d stid:%d uplink:%f tbl:%d' % (rfid, stid, (f + self.freq_table[table]['offset']) / 1000000.0, table)
                self.adjacent_data[f] = {'rfid': rfid, 'stid':stid, 'uplink': f + self.freq_table[table]['offset'], 'table': table}
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xfc) adj_sts_bcst: syid: %x rfid: %x stid: %x ch %x(%s)\n' % (log_ts.get(), m_rxid, syid, rfid, stid, ch_t, self.channel_id_to_string(ch_t)))
                if table in self.freq_table:
                    sys.stderr.write('%s [%d] tdma(0xfc) adj_sts_bcst: base freq: %s step: %s\n' % (log_ts.get(), m_rxid, self.freq_table[table]['frequency'] , self.freq_table[table]['step'] ))
        elif op == 0xfe: # Adjacent Status Broadcast Extended Explicit
            syid  = get_ordinals(msg[2:4]) & 0xfff
            rfid  = get_ordinals(msg[4:5])
            stid  = get_ordinals(msg[5:6])
            ch_t  = get_ordinals(msg[6:8])
            ch_r  = get_ordinals(msg[8:10])
            wacn  = (get_ordinals(msg[12:15]) >> 4) & 0xfffff
            table = (ch_t >> 12) & 0xf
            f     = self.channel_id_to_frequency(ch_t)
            if f and table in self.freq_table:
                self.adjacent[f] = 'rfid: %d stid:%d uplink:%f tbl:%d' % (rfid, stid, (f + self.freq_table[table]['offset']) / 1000000.0, table)
                self.adjacent_data[f] = {'rfid': rfid, 'stid':stid, 'uplink': f + self.freq_table[table]['offset'], 'table': table}
            if self.debug >= 10:
                sys.stderr.write('%s [%d] tdma(0xfe) adj_sts_bcst: wacn: %x syid: %x rfid: %x stid: %x ch %x(%s)\n' % (log_ts.get(), m_rxid, wacn, syid, rfid, stid, ch_t, self.channel_id_to_string(ch_t)))
                if table in self.freq_table:
                    sys.stderr.write('%s [%d] tdma(0xfe) adj_sts_bcst: base freq: %s step: %s\n' % (log_ts.get(), m_rxid, self.freq_table[table]['frequency'] , self.freq_table[table]['step'] ))
        else:
            if self.debug >= 10:
                m_data = get_ordinals(msg)
                sys.stderr.write('%s [%d] tdma(0x%02x) unhandled: mfid: 0x%x msg_data: 0x%x\n' % (log_ts.get(), m_rxid, op, mfid, m_data))
        return updated

    def decode_fdma_lcw(self, m_rxid, msg, curr_time):
        updated = 0
        self.last_tsbk = time.time()
        self.stats['tsbk_count'] += 1
        pb_sf_lco = get_ordinals(msg[0:1])

        if (pb_sf_lco & 0x80): # encrypted format not supported
            return 0

        if pb_sf_lco   == 0x00:     # Group Voice Channel User
            mfid = get_ordinals(msg[1:2])
            opts = get_ordinals(msg[2:3])
            ga = get_ordinals(msg[4:6])
            sa = get_ordinals(msg[6:9])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] lcw(0x00) grp_v_ch_usr: opts: 0x%02x ga: %d s: %d sa: %d\n' % (log_ts.get(), m_rxid, opts, ga, (get_ordinals(msg[3:4]) & 0x1), sa))
            updated += self.update_talkgroup_srcaddr(curr_time, ga, sa, svcopts=opts)
        elif pb_sf_lco   == 0x05:
            mfid = get_ordinals(msg[1:2])
            if mfid == 0x90:        # MFID90 LC_MOT_BSI
                char_ord = get_ordinals(msg[2:8])
                bsi = ""
                i = 42
                while (i >= 0):
                    bsi_char = (char_ord >> i) & 0x3f
                    if bsi_char != 0x00:
                        bsi += chr(bsi_char + 43)
                    i -= 6
                if self.debug >= 10 and bsi != "": # suppress NULL BSI
                    sys.stderr.write('%s [%d] lcw(0x05) lc_mot_bsi: bsi: %s\n' % (log_ts.get(), m_rxid, bsi))
        elif (pb_sf_lco & 0x3f) == 0x0f: # call termination/cancellation
            tgt = get_ordinals(msg[11:14])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] lcw(0x0f) call_termination: tgt: %d\n' % (log_ts.get(), m_rxid, tgt))
        elif (pb_sf_lco & 0x3f) == 0x27:     # adj_site_sts_bcst
            lra = get_ordinals(msg[1:2])
            ch_tx = get_ordinals(msg[3:6])
            rfss = get_ordinals(msg[7:8])
            site = get_ordinals(msg[9:10])
            ch_rx = get_ordinals(msg[11:14])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] lcw(0x27) adj_site_sts_bcst: lra: %d ch_tx: %s rfss: %d site id: %d ch_rx: %s\n' % (log_ts.get(), m_rxid, lra, self.channel_id_to_frequency(ch_tx), rfss, site, self.channel_id_to_frequency(ch_rx)))
        elif pb_sf_lco == 0x42:     # Group Voice Channel Update
            ch1 = get_ordinals(msg[1:3])
            ga1 = get_ordinals(msg[3:5])
            ch2 = get_ordinals(msg[5:7])
            ga2 = get_ordinals(msg[7:9])
            f1 = self.channel_id_to_frequency(ch1)
            f2 = self.channel_id_to_frequency(ch2)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] lcw(0x02) grp_v_ch_up f1: %s ga1: %d f2: %s ga2: %d\n' %(log_ts.get(), m_rxid, self.channel_id_to_string(ch1), ga1, self.channel_id_to_string(ch2), ga2))
            self.update_voice_frequency(f1, tgid=ga1, tdma_slot=self.get_tdma_slot(ch1))
            self.update_voice_frequency(f2, tgid=ga2, tdma_slot=self.get_tdma_slot(ch2))
            if f1 or f2:
                updated += 1
        elif pb_sf_lco == 0x44:   # Group Voice Channel Update Explicit
            opts = get_ordinals(msg[2:3])
            ga   = get_ordinals(msg[3:5])
            ch1t = get_ordinals(msg[5:7])
            ch1r = get_ordinals(msg[7:9])
            f    = self.channel_id_to_frequency(ch1t)
            if self.debug >= 10:
                sys.stderr.write('%s [%d] lco(0x04) grp_v_ch_up: opts: 0x%02x freq-t: %s freq-r: %s ga: %d\n' % (log_ts.get(), m_rxid, opts, self.channel_id_to_string(ch1t), self.channel_id_to_string(ch1r), ga))
            self.update_voice_frequency(f, tgid=ga, tdma_slot=self.get_tdma_slot(ch1t), svcopts=opts)
            if f:
                updated += 1
        elif pb_sf_lco == 0x49:   # Source ID Extension
            netid = (get_ordinals(msg[2:5]) >> 4) & 0x0fffff
            syid  = get_ordinals(msg[4:6]) & 0x0fff
            sid   = get_ordinals(msg[6:9])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] lcw(0x09) lc_source_id_ext: netid: %d, sysid: %d, sid: %d\n' % (log_ts.get(), m_rxid, netid, syid, sid))
        elif pb_sf_lco == 0x4f:   # Call Termination/Cancellation (included with DUID15/ETDU)
            sa   = get_ordinals(msg[6:9])
            if self.debug >= 10:
                sys.stderr.write('%s [%d] lco(0x0f) call_term_rel: sa: %d\n' % (log_ts.get(), m_rxid, sa))
        else:
            if self.debug >= 10:
                lcw_data = get_ordinals(msg[1:])
                sys.stderr.write('%s [%d] lcw(0x%02x) unhandled: pb: %d sf: %d lcw_data: %016x\n' % (log_ts.get(), m_rxid, (pb_sf_lco & 0x3f), ((pb_sf_lco >> 7) & 0x1), ((pb_sf_lco >> 6) & 0x1), lcw_data))
        return updated

    def find_voice_freq(self, tgid=None):
        if tgid is None:
            return (None, None)
        for freq in self.voice_frequencies:
            if self.voice_frequencies[freq]['tgid'][0] == tgid and self.voice_frequencies[freq]['tgid'][1] == tgid:
                return (freq, None)
            elif self.voice_frequencies[freq]['tgid'][0] == tgid:
                return (freq, 0)
            elif self.voice_frequencies[freq]['tgid'][1] == tgid:
                return (freq, 1)
        return (None, None)

    def update_voice_frequency(self, frequency, tgid=None, tdma_slot=None, srcaddr=None, svcopts=None):
        if not frequency:    # e.g., channel identifier not yet known
            return
        prev_freq, prev_slot = self.find_voice_freq(tgid)
        self.update_talkgroups(frequency, tgid, tdma_slot, srcaddr, svcopts)
        if frequency not in self.voice_frequencies:
            self.voice_frequencies[frequency] = {'counter':0}
            sorted_freqs = collections.OrderedDict(sorted(self.voice_frequencies.items()))
            self.voice_frequencies = sorted_freqs
            if self.debug >= 5:
                sys.stderr.write('%s [%s] new freq=%f\n' % (log_ts.get(), self.sysname, frequency/1000000.0))
        if 'tgid' not in self.voice_frequencies[frequency]:
            self.voice_frequencies[frequency]['tgid'] = [None, None]
            self.voice_frequencies[frequency]['ts'] = [0.0, 0.0]
        if prev_freq is not None and not (prev_freq == frequency and prev_slot == tdma_slot):
            if self.debug >= 5:
                sys.stderr.write("%s [%s] VF change: tgid: %s, prev_freq: %f, prev_slot: %s, new_freq: %f, new_slot: %s\n" % (log_ts.get(), self.sysname, tgid, prev_freq/1000000.0, prev_slot, frequency/1000000.0, tdma_slot))
            if prev_slot is None:
                self.voice_frequencies[prev_freq]['tgid'] = [None, None]
            else:
                self.voice_frequencies[prev_freq]['tgid'][prev_slot] = None
        curr_time = time.time()
        self.voice_frequencies[frequency]['time'] = curr_time
        self.voice_frequencies[frequency]['counter'] += 1
        if tdma_slot is None:   # FDMA mark both slots with same info
            if self.debug >= 10:
                sys.stderr.write("%s [%s] VF ts ph1: tgid: %s, freq: %f\n" % (log_ts.get(), self.sysname, tgid, frequency/1000000.0))
            for slot in [0, 1]:
                self.voice_frequencies[frequency]['tgid'][slot] = tgid
                self.voice_frequencies[frequency]['ts'][slot] = curr_time
        else:                   # TDMA mark just slot in use
            if self.debug >= 10:
                sys.stderr.write("%s [%s] VF ts ph2: tgid: %s, freq: %f, slot: %s\n" % (log_ts.get(), self.sysname, tgid, frequency/1000000.0, tdma_slot))
            self.voice_frequencies[frequency]['tgid'][tdma_slot] = tgid
            self.voice_frequencies[frequency]['ts'][tdma_slot] = curr_time

    def expire_voice_frequencies(self, curr_time):
        if curr_time < self.last_expiry_check + EXPIRY_TIMER:
            return
        self.last_expiry_check = curr_time
        for frequency in self.voice_frequencies:
            for slot in [0, 1]:
                tgid = self.voice_frequencies[frequency]['tgid'][slot]
                if tgid is not None and self.talkgroups is not None and self.talkgroups[tgid]['receiver'] is None and curr_time >= self.voice_frequencies[frequency]['ts'][slot] + FREQ_EXPIRY_TIME:
                    if self.debug >= 10:
                        sys.stderr.write("%s [%s] VF expire: tgid: %s, freq: %f, slot: %s, ts: %s\n" % (log_ts.get(), self.sysname, tgid, frequency/1000000.0, slot, log_ts.get(self.voice_frequencies[frequency]['ts'][slot])))
                    self.voice_frequencies[frequency]['tgid'][slot] = None

    def update_talkgroups(self, frequency, tgid, tdma_slot, srcaddr, svcopts):
        self.update_talkgroup(frequency, tgid, tdma_slot, srcaddr, svcopts)
        with self.patches_mutex:
            patch_list = None if tgid not in self.patches else list(self.patches[tgid]['ga'])
        if patch_list is not None:
            for ptgid in patch_list:
                self.update_talkgroup(frequency, ptgid, tdma_slot, srcaddr, svcopts)
                if self.debug >= 5:
                    sys.stderr.write('%s [%s] update_talkgroups: sg(%d) patched tgid(%d)\n' % (log_ts.get(), self.sysname, tgid, ptgid))

    def update_talkgroup(self, frequency, tgid, tdma_slot, srcaddr, svcopts):
        if self.talkgroups is None:
            return
        ui_log_update = False
        rfss_key = self.get_rfss_key()
        with self.talkgroups_mutex:
            if self.debug >= 5:
                if svcopts is None:
                    sys.stderr.write('%s [%s] set tgid=%s, srcaddr=%s, svcopts=None\n' % (log_ts.get(), self.sysname, tgid, srcaddr))
                else:
                    sys.stderr.write('%s [%s] set tgid=%s, srcaddr=%s, svcopts=0x%x\n' % (log_ts.get(), self.sysname, tgid, srcaddr, svcopts))
        
            if tgid not in self.talkgroups:
                add_default_tgid(self.talkgroups, tgid)
                if self.debug >= 5:
                    sys.stderr.write('%s [%s] new tgid=%s %s prio %d\n' % (log_ts.get(), self.sysname, tgid, self.talkgroups[tgid]['tag'], self.talkgroups[tgid]['prio']))

            if self.talkgroups[tgid]['receiver'] is not None and srcaddr is not None and srcaddr > 0 and srcaddr < 0xffffff and self.talkgroups[tgid]['srcaddr'] != srcaddr:
                ui_log_update = True

            ts = time.time()
            self.talkgroups[tgid]['time'] = ts
            self.talkgroups[tgid]['counter'] += 1
            if rfss_key not in self.talkgroups[tgid]['rfss_site_info']:
                self.talkgroups[tgid]['rfss_site_info'][rfss_key] = {}
            self.talkgroups[tgid]['rfss_site_info'][rfss_key]['frequency'] = frequency
            self.talkgroups[tgid]['rfss_site_info'][rfss_key]['tdma_slot'] = tdma_slot

            if svcopts is not None:
                self.talkgroups[tgid]['svcopts'] = svcopts
            if srcaddr is not None:
                if (self.talkgroups[tgid]['receiver'] is not None):
                    if (srcaddr > 0):
                        self.talkgroups[tgid]['srcaddr'] = srcaddr      # don't overwrite with null srcaddr for active calls
                else:
                    self.talkgroups[tgid]['srcaddr'] = srcaddr
                self.update_wuid_ts(srcaddr, tgid, ts)
            if self not in self.talkgroups[tgid]['sites']:
                self.talkgroups[tgid]['sites'].append(self)
                self.talkgroups[tgid]['sites'].sort(key=lambda p25_site: p25_site.priority)
                if self.debug > 10:
                    site_list = []
                    for site in self.talkgroups[tgid]['sites']:
                        site_list.append(site.get_rfss_key())
                    sys.stderr.write('%s [%s] tgids append site: tg=%d, sites=%s\n' % (log_ts.get(), self.sysname, tgid, site_list))

        if ui_log_update:   # log update to UI outside of the mutex protection
            freq = self.talkgroups[tgid]['rfss_site_info'][rfss_key]['frequency'] if rfss_key in self.talkgroups[tgid]['rfss_site_info'] else None
            slot = self.talkgroups[tgid]['rfss_site_info'][rfss_key]['tdma_slot'] if rfss_key in self.talkgroups[tgid]['rfss_site_info'] else None
            self.rx_ctl.log_call(self.ns_syid,
                                 self.talkgroups[tgid]['receiver'].msgq_id,
                                 freq,
                                 slot,
                                 self.talkgroups[tgid]['prio'],
                                 tgid,
                                 self.talkgroups[tgid]['tag'],
                                 srcaddr,
                                 self.get_rid_tag(srcaddr))

    def update_talkgroup_srcaddr(self, curr_time, tgid, srcaddr, svcopts=None):
        if self.talkgroups is None:
            return
        ui_log_update = False
        if (tgid is None or tgid <= 0 or srcaddr is None or srcaddr <= 0 or srcaddr >= 0xffffff or
            tgid not in self.talkgroups or self.talkgroups[tgid]['receiver'] is None):
            return 0

        if self.talkgroups[tgid]['srcaddr'] != srcaddr:
            ui_log_update = True

        with self.talkgroups_mutex:
            if svcopts is not None:
                self.talkgroups[tgid]['svcopts'] = svcopts
            self.talkgroups[tgid]['srcaddr'] = srcaddr
            add_default_rid(self.sourceids, srcaddr)
            self.sourceids[srcaddr]['counter'] += 1
            self.sourceids[srcaddr]['time'] = curr_time
            if tgid not in self.sourceids[srcaddr]['tgs']:
                self.sourceids[srcaddr]['tgs'][tgid] = 1;
            else:
                self.sourceids[srcaddr]['tgs'][tgid] += 1;
            self.sourceid_history.record(srcaddr, tgid, curr_time)

        if ui_log_update:   # log update to UI outside of the mutex protection
            rfss_key = self.get_rfss_key()
            freq = self.talkgroups[tgid]['rfss_site_info'][rfss_key]['frequency'] if rfss_key in self.talkgroups[tgid]['rfss_site_info'] else None
            slot = self.talkgroups[tgid]['rfss_site_info'][rfss_key]['tdma_slot'] if rfss_key in self.talkgroups[tgid]['rfss_site_info'] else None
            self.rx_ctl.log_call(self.ns_syid,
                                 self.talkgroups[tgid]['receiver'].msgq_id,
                                 freq,
                                 slot,
                                 self.talkgroups[tgid]['prio'],
                                 tgid,
                                 self.talkgroups[tgid]['tag'],
                                 srcaddr,
                                 self.get_rid_tag(srcaddr))

        return 1

    def expire_talkgroups(self, curr_time):
        if self.talkgroups is None or curr_time < self.last_expiry_check + EXPIRY_TIMER:
            return

        self.last_expiry_check = curr_time
        tg_expire_list = []
        # done in two steps so the critical sections can be decoupled
        # step 1 - build an expiry list with the talkgroups_mutex locked
        with self.talkgroups_mutex:
            for tgid in self.talkgroups:
                if (self.talkgroups[tgid]['receiver'] is not None) and (curr_time >= self.talkgroups[tgid]['time'] + TGID_EXPIRY_TIME):
                    tg_expire_list.append(tgid)
                else:
                    self.talkgroups[tgid]['sites'] = []

        # step 2 - expire the individual talkgroups with the talkgroups_mutex unlocked
        for tgid in tg_expire_list:
            if self.talkgroups[tgid]['receiver'] is not None:   # re-validate receiver still assigned to this tgid and was not released by a different thread
                if self.debug > 1:
                    sys.stderr.write("%s [%s] expiring tg(%d), freq(%f), slot(%s)\n" % (log_ts.get(), self.sysname, tgid, (self.talkgroups[tgid]['rfss_site_info'][self.get_rfss_key()]['frequency']/1e6), get_slot(self.talkgroups[tgid]['rfss_site_info'][self.get_rfss_key()]['tdma_slot'])))
                self.talkgroups[tgid]['receiver'].expire_talkgroup(reason="expiry")

    def add_patch(self, sg, ga_list):
        with self.patches_mutex:
            if sg not in self.patches:
                self.patches[sg] = {}
                self.patches[sg]['ga'] = {}    # member ga -> time last announced
                self.patches[sg]['ts'] = time.time()

            for ga in ga_list:
                if (ga != sg):
                    self.patches[sg]['ts'] = time.time() # update timestamp
                    for old_sg in [k for k in self.patches if k != sg and ga in self.patches[k]['ga']]:
                        # a group is in only one regroup at a time (TIA-102.AABH 2.2.2.4)
                        del self.patches[old_sg]['ga'][ga]
                        if self.debug >= 5:
                            sys.stderr.write("%s [%s] add_patch: tgid(%d) moved from sg(%d) to sg(%d)\n" % (log_ts.get(), self.sysname, ga, old_sg, sg))
                        if len(self.patches[old_sg]['ga']) == 0:
                            del self.patches[old_sg]
                    if ga not in self.patches[sg]['ga'] and self.debug >= 5:
                        sys.stderr.write("%s [%s] add_patch: tgid(%d) is patched to sg(%d)\n" % (log_ts.get(), self.sysname, ga, sg))
                    self.patches[sg]['ga'][ga] = self.patches[sg]['ts'] # and this member's

            if len(self.patches[sg]['ga']) == 0:
                del self.patches[sg]

    def del_patch(self, sg, ga_list):
        if sg not in self.patches:
            return

        with self.patches_mutex:
            for ga in ga_list:
                if ga in self.patches[sg]['ga']:
                    del self.patches[sg]['ga'][ga]
                    if self.debug >= 5:
                        sys.stderr.write("%s [%s] del_patch: tgid(%d) is unpatched from sg(%d)\n" % (log_ts.get(), self.sysname, ga, sg))

            if (sg in ga_list) or (len(self.patches[sg]['ga']) == 0):
                del self.patches[sg]
                if self.debug >= 5:
                    sys.stderr.write("%s del_patch: deleting patch sg(%d)\n" % (log_ts.get(), sg))

    def expire_patches(self):
        updated = 0
        with self.patches_mutex:
            time_now = time.time()
            for sg in list(self.patches):
                # members are re-announced while patched: drop one that stopped being announced (e.g. moved
                # to another supergroup) without waiting for the whole patch to expire
                for ga in [ga for ga, ts in self.patches[sg]['ga'].items() if time_now > (ts + PATCH_EXPIRY_TIME)]:
                    del self.patches[sg]['ga'][ga]
                    updated += 1
                    if self.debug >= 5:
                        sys.stderr.write("%s [%s] expire_patches: tgid(%d) no longer patched to sg(%d)\n" % (log_ts.get(), self.sysname, ga, sg))
                if (time_now > (self.patches[sg]['ts'] + PATCH_EXPIRY_TIME)) or (len(self.patches[sg]['ga']) == 0):
                    updated += 1
                    del self.patches[sg]
                    if self.debug >= 5:
                        sys.stderr.write("%s [%s] expire_patches: expiring patch sg(%d)\n" % (log_ts.get(), self.sysname, sg))
        return updated

    def get_rid_tag(self, srcaddr):
        if srcaddr is None or srcaddr not in self.sourceids:
            return ""
        else:
            return self.sourceids[srcaddr]['tag']

    def register_suid(self, wacn_id, sys_id, source_id, src_addr, ts):
        if (source_id == 0 or sys_id == 0 or wacn_id == 0 or src_addr == 0):
            return None
        suid = ("%05x%03x%06x" % (wacn_id, sys_id, source_id))
        wuid = ("%06x" % src_addr)
        if suid in self.registered_suids and self.registered_suids[suid]['wuid'] != wuid:
            self.deregister_suid(wacn_id, sys_id, source_id)
        tag = self.get_rid_tag(src_addr)
        with self.suids_mutex:
            if suid not in self.registered_suids:
                self.registered_suids[suid] = {"rfid": self.rfss_rfid, "stid": self.rfss_stid, "wuid" : wuid, "tag" : tag, "aff_sgid" : 0, "ts": ts}
                self.registered_wuids[wuid] = {"rfid": self.rfss_rfid, "stid": self.rfss_stid, "suid" : suid, "tag" : tag, "aff_aga"  : 0, "aff_ga"  : 0, "ts": ts}
                if self.debug >= 10:
                    sys.stderr.write("%s [%s] register_suid: suid(%s), wuid(%d)\n" % (log_ts.get(), self.sysname, suid, int(wuid, 16)))
            else:
                self.registered_suids[suid]['ts'] = ts
                self.registered_wuids[wuid]['ts'] = ts
        return suid

    def deregister_suid(self, wacn_id, sys_id, source_id):
        if (source_id == 0 or sys_id == 0 or wacn_id == 0):
            return
        suid = ("%05x%03x%06x" % (wacn_id, sys_id, source_id))
        if suid in self.registered_suids:
            with self.suids_mutex:
                wuid = self.registered_suids[suid]['wuid']
                self.registered_suids.pop(suid, None)
                self.registered_wuids.pop(wuid, None)
            if self.debug >= 10:
                sys.stderr.write("%s [%s] deregister_suid: suid(%s), wuid(%d)\n" % (log_ts.get(), self.sysname, suid, int(wuid, 16)))

    def affiliate_sgid(self, wacn_id, sys_id, group_id, group_addr, ann_group_addr, src_addr, ts):
        if (sys_id == 0 or wacn_id == 0 or src_addr == 0):
            return None

        wuid = ("%06x" % src_addr)
        if (wuid not in self.registered_wuids and 
            self.register_suid(wacn_id, sys_id, src_addr, src_addr, ts) is None):   # this only legitimately works for same-system where source_id == src_addr
            return None

        suid = self.registered_wuids[wuid]['suid']
        sgid = ("%05x%03x%04x" % (wacn_id, sys_id, group_id))
        with self.suids_mutex:
            if self.registered_suids[suid]['aff_sgid'] != sgid:
                self.registered_suids[suid]['aff_sgid'] = sgid
                self.registered_wuids[wuid]["aff_aga"] = ann_group_addr
                self.registered_wuids[wuid]["aff_ga"] = group_addr
                if self.debug >= 10:
                    sys.stderr.write("%s [%s] affiliate_sgid: suid(%s), sgid(%s), wuid(%d), aga(%d), ga(%d)\n" % (log_ts.get(), self.sysname, suid, sgid, int(wuid, 16), ann_group_addr, group_addr))
            self.registered_suids[suid]['ts'] = ts
            self.registered_wuids[wuid]["ts"] = ts
        return sgid

    def update_wuid_ts(self, src_addr, tgid, ts):
        if (src_addr == 0 or src_addr == 0xffffff):
            return

        wuid = ("%06x" % src_addr) 
        if (wuid not in self.registered_wuids and 
            self.affiliate_sgid(self.ns_wacn, self.ns_syid, tgid, tgid, 0, src_addr, ts) is None):    # making assumption WUID is local not roaming
            return

        suid = self.registered_wuids[wuid]['suid']
        with self.suids_mutex:
            self.registered_suids[suid]['ts'] = ts
            self.registered_wuids[wuid]["ts"] = ts
        if self.debug >= 10:
            sys.stderr.write("%s [%s] update_wuid_ts: suid(%s), wuid(%d)\n" % (log_ts.get(), self.sysname, suid, int(wuid, 16)))

    def expire_registrations(self):
        expired_suids = []
        ts_now = time.time()
        if ts_now < (self.expire_registrations_check + 300.0):                      # run this check once every 5 minutes
            return

        # Build the expiry list first (no mutex lock needed)
        self.expire_registrations_check = ts_now
        for suid in sorted(self.registered_suids.keys()):
            if ts_now > (self.registered_suids[suid]['ts'] + WUID_EXPIRY_TIME):
                expired_suids.append(suid)

        # Delete the expired entries (with mutex lock)
        with self.suids_mutex:
            for suid in expired_suids:
                wuid = self.registered_suids[suid]['wuid']
                self.registered_suids.pop(suid, None)
                self.registered_wuids.pop(wuid, None)
                if self.debug >= 10:
                    sys.stderr.write("%s [%s] expire_registrations: remove expired suid(%s), wuid(%d)\n" % (log_ts.get(), self.sysname, suid, int(wuid, 16)))

    def dump_tgids(self):
        if self.talkgroups is None:
            return
        sys.stderr.write("%s [%s] Known talkgroup ids: {\n" % (log_ts.get(), self.sysname))
        for tgid in sorted(self.talkgroups.keys()):
            sys.stderr.write('%d\t"%s"\t%d\t#%d\n' % (tgid, self.talkgroups[tgid]['tag'], self.talkgroups[tgid]['prio'], self.talkgroups[tgid]['counter']));
        sys.stderr.write("}\n") 

    def dump_patches(self):
        sys.stderr.write("%s [%s] Active patches: {\n" % (log_ts.get(), self.sysname))
        for sgid in sorted(self.patches.keys()):
            sys.stderr.write('%d\t%s\t"%s"\n' % (sgid, log_ts.get(self.patches[sgid]['ts']), set(self.patches[sgid]['ga'])));
        sys.stderr.write("}\n") 

    def dump_rids(self):
        sys.stderr.write("%s [%s] Known radio ids: {\n" % (log_ts.get(), self.sysname))
        for rid in sorted(self.sourceids.keys()):
            sys.stderr.write('%d\t"%s"\t# tgids %s\n' % (rid, self.sourceids[rid]['tag'], self.sourceids[rid]['tgs']));
        sys.stderr.write("}\n") 

    def dump_wuids(self):
        sys.stderr.write("%s [%s] Registered subscriber unit ids: {\n" % (log_ts.get(), self.sysname))
        for wuid in sorted(self.registered_wuids.keys()):
            ts = self.registered_wuids[wuid]['ts']
            fmt_ts = "{:s}{:s}".format(time.strftime("%m/%d/%y %H:%M:%S",time.localtime(ts)),"{:.6f}".format(ts - int(ts)).lstrip("0"))
            sys.stderr.write('%d\ttag(%14s)\tsuid(%s)\taffil_grp(%5d)\tann_grp(%5d)\tlast(%s)\n' % (int(wuid, 16), self.registered_wuids[wuid]['tag'], self.registered_wuids[wuid]['suid'], self.registered_wuids[wuid]['aff_ga'], self.registered_wuids[wuid]['aff_aga'], fmt_ts));
        sys.stderr.write("}\n") 

    def to_json(self):  # ugly but required for compatibility with P25 trunking and terminal modules
        wacn_system_id_str = "%05X.%03X" % (self.ns_wacn, self.ns_syid) if self.ns_syid is not None else "---------"
        rfss_site_id_str   = "%d.%d" % (self.rfss_rfid, self.rfss_stid) if (self.rfss_rfid is not None and self.rfss_stid is not None) else "--"

        d = {}
        d['type']           = 'p25'
        d['site']           = self.sysname
        d['system']         = self.system.name if self.ns_valid else None
        d['top_line']       = 'P25'
        d['top_line']      += ' %s' % self.callsign if self.callsign != "" else ''
        d['top_line']      += '  System %s' % (wacn_system_id_str)
        d['top_line']      += '  Site %s' % (rfss_site_id_str)
        d['top_line']      += '  NAC %3X' % (self.nac)
        d['top_line']      += '  CC %f' % ((self.rfss_chan if self.rfss_chan is not None else self.cc_list[self.cc_index]) / 1e6)
        d['top_line']      += '  tsbks %d' % (self.stats['tsbk_count'])
        d['callsign']       = self.callsign
        d['nac']            = self.nac
        d['syid']           = self.rfss_syid
        d['rfid']           = self.rfss_rfid
        d['stid']           = self.rfss_stid
        d['sysid']          = self.ns_syid
        d['rxchan']         = self.rfss_chan
        d['txchan']         = self.rfss_txchan
        d['wacn']           = self.ns_wacn
        d['network_active'] = self.rfss_network_active  # 0 == site running failsoft (RFSS_STS_BCST 'A' bit)
        d['lra']            = self.rfss_lra
        d['encryption_algid'] = self.encryption_algid  # not None => encrypted control channel (P_PARM_BCST)
        d['secondary']      = list(self.secondary.keys())
        d['frequencies']    = {}
        d['frequency_data'] = {}
        d['patch_data']     = {}
        d['wuid_data']      = {}
        d['last_tsbk']      = self.last_tsbk

        t = time.time()

        # Get all current frequencies we know about (CC, alternate CC, VC)
        self.expire_voice_frequencies(t)
        all_freqs = list(self.voice_frequencies.keys()) + list(self.secondary.keys())
        if self.rfss_chan != None:
            all_freqs += [int(self.rfss_chan)]

        for f in all_freqs:
            # Type-specific parameters
            time_ago = None
            count = 0
            if f in self.voice_frequencies:
                chan_type = "voice"
                time_ago = t - self.voice_frequencies[f]['time']
                count = self.voice_frequencies[f]['counter']
            if f in self.secondary:
                chan_type = "alternate"
            if f == self.rfss_chan:
                chan_type = "control"
                time_ago = t - self.last_tsbk
                count = self.stats['tsbk_count']

            # Show time in appropriate units based on how long ago - useful for some high-capacity/low-traffic sites
            tgids = []
            if time_ago == None:
                time_ago_str = "Never"
            elif time_ago < TGID_EXPIRY_TIME:
                time_ago_str = "  Now"
                # Only show TGID if we believe the call is currently ongoing
                if f in self.voice_frequencies:
                    tgids = [get_tgid(self.voice_frequencies[f]['tgid'][0]), get_tgid(self.voice_frequencies[f]['tgid'][1])]
            elif time_ago < (60.0):
                time_ago_str = "%4.1fs" % (time_ago)
            elif time_ago < (60.0 * 60.0):
                time_ago_str = "%4.1fm" % (time_ago / 60.0)
            elif time_ago < (60.0 * 60.0 * 24.0):
                time_ago_str = "%4.1fh" % (time_ago / 60.0 / 60.0)
            else:
                time_ago_str = "%4.1fd" % (time_ago / 60.0 / 60.0 / 24.0)

            # Format here to show in theses console viewer
            time_ago_ncurses_str = time_ago_str + " ago" if time_ago_str != "Never" and time_ago_str != "  Now" else time_ago_str + "    "

            if chan_type == "control":
                f_type = "pri-cc"
            elif chan_type == "alternate":
                f_type = "alt-cc"
            else:
                f_type = "voice "
            if len(tgids) == 1 or (len(tgids) == 2 and tgids[0] == tgids[1]):
                d['frequencies'][f] = '- %f  %s [     %5s     ]  %s  count %d' % ((f / 1e6), f_type, tgids[0], time_ago_ncurses_str, count)
            elif len(tgids) == 2:
                d['frequencies'][f] = '- %f  %s [ %5s | %5s ]  %s  count %d' % ((f / 1e6), f_type, tgids[1], tgids[0], time_ago_ncurses_str, count)
            else:
                d['frequencies'][f] = '- %f  %s [               ]  %s  count %d' % ((f / 1e6), f_type, time_ago_ncurses_str, count)

            tags = []
            srcaddrs = []
            srctags = []
            for tgid in tgids:
                if self.talkgroups is None or tgid is None or tgid == "":
                    continue
                try:
                    tgid_int = int(tgid)
                    tag = self.talkgroups.get(tgid_int, {}).get('tag', None)
                    srcaddr = self.talkgroups[tgid_int]['srcaddr']
                    srctag = self.get_rid_tag(self.talkgroups[tgid_int]['srcaddr'])
                except (ValueError, TypeError) as e:
                    if self.debug >= 10:
                        sys.stderr.write(f"Error converting TGID '{tgid}' to int: {e}\n")
                    tag = None
                    srcaddr = None
                    srctag = None
                tags.append(tag)
                srcaddrs.append(srcaddr)
                srctags.append(srctag)

            # The easy part: send pure JSON and let the display layer handle formatting
            d['frequency_data'][f] = {'type': chan_type, 'tgids': tgids, 'last_activity': time_ago_str, 'counter': count, 'tags': tags, 'srcaddrs': srcaddrs, 'srctags': srctags}

        # Patches
        self.expire_patches()
        for sg in sorted(self.patches.keys()):
            d['patch_data'][sg] = {}
            for ga in sorted(self.patches[sg]['ga']):
                sg_dec = "%5d" % (sg)
                ga_dec = "%5d" % (ga)
                sg_tag = self.talkgroups.get(sg, {}).get('tag', None) if self.talkgroups is not None else sg_dec
                ga_tag = self.talkgroups.get(ga, {}).get('tag', None) if self.talkgroups is not None else ga_dec
                d['patch_data'][sg][ga] = {'sg': sg_dec, 'sgtag': sg_tag, 'ga': ga_dec, 'gatag': ga_tag}

        # Adjacent sites
        d['adjacent_data'] = self.adjacent_data

        # Band Plan (from iden_up)
        d['band_plan'] = self.freq_table

        return json.dumps(d)

    # Subscriber Registrations
    def get_sub_reg(self):
        d = {}
        self.expire_registrations()
        with self.suids_mutex:
            d['wuid_data'] = {}
            for wuid in sorted(self.registered_wuids.keys()):
                d['wuid_data'][wuid] = {'rfss'        : self.registered_wuids[wuid]['rfid'],
                                        'site'        : self.registered_wuids[wuid]['stid'],
                                        'suid'        : self.registered_wuids[wuid]['suid'],
                                        'srcaddr'     : int(wuid, 16),
                                        'tag'         : self.registered_wuids[wuid]['tag'],
                                        'aff_ga'      : self.registered_wuids[wuid]['aff_ga'],
                                        'aff_ga_tag'  : self.talkgroups.get(self.registered_wuids[wuid]['aff_ga'], {}).get('tag', None),
                                        'aff_aga'     : self.registered_wuids[wuid]['aff_aga'],
                                        'aff_aga_tag' : self.talkgroups.get(self.registered_wuids[wuid]['aff_aga'], {}).get('tag', None),
                                        'time'        : self.registered_wuids[wuid]['ts']}

        return json.dumps(d)

#################
# Radio Id history class
class rid_history(object):
    def __init__(self, rids, maxlen = 5):
        self.rid_history = collections.deque((), maxlen)    # deque object self-trims when size would exceed maxlen elements
        self.rids = rids

        while len(self.rid_history) < self.rid_history.maxlen:
            self.rid_history.appendleft({"rid":None, "tgid":None, "ts":0.0})

    def record(self, rid, tgid, ts = time.time()):
        if rid is None:
            return

        if (self.rid_history[0]['rid'] == rid) and (self.rid_history[0]['tgid'] == tgid):
            self.rid_history[0]['ts'] = ts
        else:
            self.rid_history.appendleft({"rid": rid, "tgid": tgid, "ts": ts})

    def dump(self):
        sys.stderr.write("Last %d active radio ids {\n" % self.rid_history.maxlen)
        for rid_entry in reversed(self.rid_history):
            if rid_entry['rid'] is None:
                continue
            if rid_entry['rid'] in self.rids:
                rid_tag = self.rids[rid_entry['rid']]['tag']
            else:
                rid_tag = ""
            sys.stderr.write("@ %s rid(%s), rtag(%s), tg(%s)\n" % (log_ts.get(rid_entry['ts']), rid_entry['rid'], rid_tag.center(14)[:14], rid_entry['tgid']))
        sys.stderr.write("}\n")

#################
# Motorola Talker Alias decoder class
# Based on DSD-FME dsd_alias.c which was in turn based on Ilya Smirnov's SDRTrunk
#
class mot_talker_alias(object):
    def __init__(self, debug, msgq_id):
        self.moto_alias_lut = [
          0xD2, 0xF6, 0xD4, 0x2B, 0x63, 0x49, 0x94, 0x5E, 0xA7, 0x5C, 0x70, 0x69, 0xF7, 0x08, 0xB1, 0x7D,
          0x38, 0xCF, 0xCC, 0xD8, 0x51, 0x8F, 0xD5, 0x93, 0x6A, 0xF3, 0xEF, 0x7E, 0xFB, 0x64, 0xF4, 0x35,
          0x27, 0x07, 0x31, 0x14, 0x87, 0x98, 0x76, 0x34, 0xCA, 0x92, 0x33, 0x1B, 0x4F, 0x8C, 0x09, 0x40,
          0x32, 0x36, 0x77, 0x12, 0xD3, 0xC3, 0x01, 0xAB, 0x72, 0x81, 0x95, 0xC9, 0xC0, 0xE9, 0x65, 0x52,
          0x24, 0x30, 0x1C, 0xDB, 0x88, 0xE8, 0x97, 0x9D, 0x58, 0x26, 0x04, 0x39, 0xAC, 0x2A, 0x9E, 0xAA,
          0x25, 0xD7, 0xCE, 0xEB, 0x96, 0xF5, 0x0E, 0x8D, 0xDC, 0xA9, 0x2F, 0xDD, 0x1F, 0xEA, 0x91, 0xB7,
          0xD6, 0x89, 0x8B, 0xD1, 0xB0, 0x99, 0x13, 0x7A, 0xE7, 0x9A, 0xB5, 0x86, 0xFF, 0x46, 0x85, 0xB2,
          0x73, 0xDA, 0xBF, 0xD0, 0x71, 0xCB, 0x4D, 0x80, 0x15, 0x67, 0x16, 0x1A, 0x20, 0x8E, 0x45, 0x3E,
          0xF2, 0x2E, 0x66, 0x90, 0x74, 0x8A, 0x6F, 0x78, 0xBB, 0x53, 0x03, 0x11, 0x68, 0xCD, 0x44, 0x17,
          0x28, 0x5F, 0x1E, 0x84, 0x75, 0x79, 0x6E, 0x9B, 0x2C, 0xBE, 0x62, 0x2D, 0xF1, 0x7C, 0xB8, 0x83,
          0xD9, 0x4E, 0x6D, 0x02, 0x61, 0x3D, 0xA8, 0x06, 0xB9, 0xF8, 0x9C, 0x37, 0x3A, 0x23, 0xC1, 0x50,
          0xED, 0x9F, 0xAF, 0x3B, 0xBD, 0x82, 0xBA, 0xA0, 0xDF, 0xC2, 0x47, 0x22, 0xF0, 0xEE, 0xA1, 0xFE,
          0xA2, 0x10, 0x5B, 0x48, 0x57, 0xA3, 0x05, 0x60, 0x7B, 0x0D, 0xF9, 0x6C, 0xB3, 0x56, 0x4C, 0xBC,
          0x29, 0xA4, 0x0F, 0xEC, 0xB6, 0xA5, 0xA6, 0x3C, 0x7F, 0x6B, 0xB4, 0x21, 0xAD, 0xAE, 0xC4, 0xC8,
          0xC5, 0x5D, 0xDE, 0xE0, 0x1D, 0x19, 0x4B, 0xC6, 0x0C, 0x3F, 0x5A, 0xC7, 0xE1, 0x59, 0x55, 0x54,
          0x4A, 0x43, 0x42, 0xE2, 0xE3, 0xFA, 0x00, 0xE4, 0xE5, 0x18, 0x41, 0x0B, 0x0A, 0xE6, 0xFC, 0xFD
        ]

        self.debug = debug
        self.msgq_id = msgq_id
        self.raw_data = 0
        self.block_data = 0
        self.current_sn = 0
        self.current_ta_len = 0
        self.current_bit_count = 0
        self.block_bit_count = 0
        self.next_bn = 0
        self.alias = ""
        self.valid = False

    def reset(self):
        self.valid = False
        self.current_sn = 0
        self.current_ta_len = 0
        self.current_bit_count = 0
        self.block_bit_count = 0
        self.next_bn = 0
        self.raw_data = 0
        self.block_data = 0

    def rx_header(self, sn, bn, ta_len, payload):
        self.valid = False
        self.current_sn = sn
        self.current_ta_len = ta_len
        self.current_bit_count = 136
        self.next_bn = 1
        self.raw_data = payload   # 136 bits
        
    def rx_block(self, sn, bn, bit_count, payload):
        if (bn != self.next_bn) or (sn != self.current_sn) or (bit_count == 0) or (payload == 0): # basic validation and sequencing
            self.reset()
            return False # Validation failure
        self.raw_data = (self.raw_data << bit_count) | payload
        self.current_bit_count += bit_count
        if bn < self.current_ta_len:
            self.next_bn += 1
            return False # More blocks to come
        shiftreg = self.raw_data
        null_count = 0;
        while ((shiftreg & 0xff) == 0):
            shiftreg = shiftreg >> 8
            null_count += 8
        self.block_bit_count  = self.current_bit_count - null_count
        self.block_data = self.raw_data >> null_count
        rxd_crc = self.block_data & 0xffff
        crc_block_data = self.block_data & ((2 ** (self.block_bit_count - 72)) - 1)
        crc_block_data >>= 16 # drop the embedded crc from the data
        crc_block_len = self.block_bit_count - 72 - 16
        calc_crc = ComputeCrcCCITT16d(crc_block_data, crc_block_len)
        if (calc_crc != rxd_crc):
            return False # CRC Failure

        self.decode_mot_alias(self.block_data, self.block_bit_count)
        return True

    def decode_mot_alias(self, block_data, bit_count):
        encoded_block = []
        decoded_block = []

        block_data >>= 16   # drop the embedded crc
        num_bytes = ((bit_count - 72) // 8) - 9 # number of bytes in alias portion of data

        # first convert the bits to a list of bytes
        i = num_bytes
        while (i > 0):
            encoded_block.insert(0, (block_data & 0xff))
            decoded_block.insert(0, 0x0)
            block_data >>= 8
            i -= 1

        accumulator = num_bytes
        i = 0
        while (i < num_bytes):
            accum_mult = ((accumulator * 293) + 0x72e9) & 0xffff
            lut        = self.moto_alias_lut[encoded_block[i]]
            mult1      = (lut - (accum_mult >> 8)) & 0xff
            mult2      = 1
            shortstop  = (accum_mult | 0x1) & 0xff
            increment  = (shortstop << 1) & 0xff
            while (shortstop != 1):
                shortstop = (shortstop + increment) & 0xff
                mult2     = (mult2 + 2) & 0xff
            decoded_block[i] = (mult1 * mult2) & 0xff
            accumulator = (accumulator + encoded_block[i] + 1) & 0xffff
            i += 1

        encoded = bytearray(encoded_block).hex()
        decoded = bytearray(decoded_block).hex()
        sys.stderr.write("E: %s\nD: %s\n" % (encoded, decoded))

#################
# P25 receiver class
class p25_receiver(object):
    def __init__(self, debug, msgq_id, frequency_set, fa_ctrl, site, config, freq = 0):
        self.debug = debug
        self.msgq_id = msgq_id
        self.config = config
        self.name = str(from_dict(config, 'name', str(msgq_id)))
        self.frequency_set = frequency_set
        self.fa_ctrl = fa_ctrl
        self.site = site
        self.destination = from_dict(config, 'destination', "")
        self.tuned_frequency = freq
        self.tuner_idle = False
        self.talkgroups = self.site.get_talkgroups()
        self.crypt_behavior = self.site.get_crypt_behavior()
        self.current_nac = 0
        self.current_tgid = None
        self.current_slot = None
        self.current_stream = None
        self.vc_retries = 0
        self.tune_ts = None
        self.mot_talker_alias = None
        
        self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'crypt_behavior', 'behavior': self.crypt_behavior})
        sys.stderr.write("%s [%d] crypt behavior: %d\n" % (log_ts.get(), self.msgq_id, self.crypt_behavior))

    def set_debug(self, dbglvl):
        self.debug = dbglvl

    def log_call(self, freq, slot, prio, tgid, rid):
        self.site.log_call(self.msgq_id, freq, slot, prio, tgid, rid)

    def post_init(self):
        if self.debug >= 1:
            sys.stderr.write("%s [%d] Initializing P25 receiver: %s\n" % (log_ts.get(), self.msgq_id, from_dict(self.config, 'name', str(self.msgq_id))))
        nac, wacn, sysid, valid = self.site.get_tdma_params() # check for xormask preload
        if valid and self.fa_ctrl is not None:
            self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'set_xormask', 'nac': nac, 'wacn': wacn, 'sysid': sysid})
        self.idle_rx()

    def set_nac(self, nac):
        if self.current_nac != nac:
            self.current_nac = nac
            # Leave the receiver open (nac=0)
            #self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'set_nac', 'nac': nac})

    def get_freq_slot(self, tgid):
        if tgid is None or self.site is None or self.talkgroups is None or tgid not in self.talkgroups:
            return None, None
        rfss_key = self.site.get_rfss_key()
        if rfss_key not in self.talkgroups[tgid]['rfss_site_info']:
            return None, None
        return self.talkgroups[tgid]['rfss_site_info'][rfss_key]['frequency'], self.talkgroups[tgid]['rfss_site_info'][rfss_key]['tdma_slot']

    def idle_rx(self):
        if not (self.tuner_idle or self.site.has_cc(self.msgq_id)): # don't idle a control channel or an already idle receiver
            if self.debug >= 5:
                sys.stderr.write("%s [%d] idling receiver\n" % (log_ts.get(), self.msgq_id))
            if self.fa_ctrl is not None:
                self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'set_slotid', 'slotid': 4})      # disable receiver (idle)
            self.tuner_idle = True
            self.current_slot = None
            self.current_tgid = None

    def tune_cc(self, freq):
        if freq is None or int(freq) == 0:  # freq will be None when there is already another receiver listening to the control channel
            self.idle_rx()
            return

        if self.current_nac != self.site.get_nac():
            self.set_nac(self.site.get_nac())

        if self.tuner_idle:
            if self.fa_ctrl is not None:
                self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'set_slotid', 'slotid': 0})     # enable receiver
            self.tuner_idle = False
        if self.debug >= 5:
            sys.stderr.write("%s [%d] set control channel=%f\n" % (log_ts.get(), self.msgq_id, freq/1e6))
        tune_params = {'tuner':   self.msgq_id,
                       'sigtype': "P25",
                       'freq':    freq,
                       'rate':    self.site.cc_rate,
                       'tdma':    None}
        self.frequency_set(tune_params)
        self.tuned_frequency = freq
        self.current_slot = None

    def tune_voice(self, freq, tgid, slot, destination = ""):
        if freq is None or int(freq) == 0 or tgid is None:
            return

        if self.destination != destination and self.fa_ctrl is not None:
            self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'set_destination', 'destination': destination})     # set audio destination
            self.destination = destination

        self.tune_ts = time.time()                                                          # save timestamp at start of tuning

        if self.tuner_idle:
            if self.fa_ctrl is not None:
                self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'set_slotid', 'slotid': 0})     # enable receiver
            self.tuner_idle = False
        else:
            if self.debug >= 5:
                sys.stderr.write("%s [%d] releasing control channel\n" % (log_ts.get(), self.msgq_id))
            self.site.release_cc(self.msgq_id)                 # release control channel responsibility

        if self.current_nac != self.site.get_nac():
            self.set_nac(self.site.get_nac())

        if (freq != self.tuned_frequency) or (slot != self.current_slot):
            nac, wacn, sysid, valid = self.site.get_tdma_params()
            if slot is not None and not valid:                   # Can only tune tdma voice channel if nac/wacn/sysid are known
                sys.stderr.write("%s [%d] cannot tune voice channel; wacn/sysid not yet known\n" % (log_ts.get(), self.msgq_id))
                return

            if self.debug >= 5:
                sys.stderr.write("%s [%d] tune_voice: freq=%f, slot=%s, tgid=%d, destination=%s\n" % (log_ts.get(), self.msgq_id, (freq/1e6), slot, tgid, destination)) 

            tune_params = {'tuner':   self.msgq_id,
                           'sigtype': "P25",
                           'freq':    get_frequency(freq),
                           'tgid':    tgid,
                           'rate':    4800 if slot is None else 6000,
                           'tdma':    slot,
                           'tag':     self.talkgroups[tgid]['tag'],
                           'system':  self.config['trunking_sitename'],
                           'nac':     nac,
                           'wacn':    wacn,
                           'sysid':   sysid}
            self.frequency_set(tune_params)
            self.tuned_frequency = freq

        self.vc_retries = 0
        self.current_tgid = tgid
        self.current_slot = slot
        if self.current_stream and not self.current_stream.hold_mode:
            self.current_stream.hold_tgid = None
            self.current_stream.hold_until = time.time()
        with self.site.talkgroups_mutex:
            self.talkgroups[tgid]['receiver'] = self

    def process_qmsg(self, msg, curr_time):
        updated = 0
        m_proto = ctypes.c_int16(msg.type() >> 16).value  # upper 16 bits of msg.type() is signed protocol
        if m_proto != 0: # P25 m_proto=0
            return updated

        m_type = ctypes.c_int16(msg.type() & 0xffff).value
        m_rxid = int(msg.arg1()) >> 1
        m_ts = float(msg.arg2())

        if (m_type == -1):  # Channel Timeout
            updated += 1
            if self.current_tgid is None:
                if self.site.has_cc(self.msgq_id):
                    if ((self.debug > 1) and (self.site.cc_retries == 0)) or (self.debug > 10):  # only log once per timeout unless log level > 10
                        sys.stderr.write("%s [%d] control channel timeout, freq(%f)\n" % (log_ts.get(), self.msgq_id, (self.tuned_frequency/1e6)))
                    self.tune_cc(self.site.timeout_cc(self.msgq_id))
            else:
                if self.debug > 1:
                    sys.stderr.write("%s [%d] voice channel timeout, freq(%f)\n" % (log_ts.get(), self.msgq_id, (self.tuned_frequency/1e6)))
                self.vc_retries += 1
                if self.vc_retries >= VC_TIMEOUT_RETRIES:
                    self.expire_talkgroup(reason="timeout")
            return updated

        elif m_type == -3: # P25 call data (srcaddr, grpaddr, encryption)
            if self.debug > 10:
                sys.stderr.write("%s [%d] process_qmsg: P25 info: %s\n" % (log_ts.get(), self.msgq_id, msg.to_string()))
            js = json.loads(msg.to_string())
            grpaddr = from_dict(js, 'grpaddr', 0)
            srcaddr = from_dict(js, 'srcaddr', 0)
            encrypted = from_dict(js, 'encrypted', -1)
            algid = from_dict(js, 'algid', -1)
            keyid = from_dict(js, 'keyid', -1)

            if (self.current_tgid is None) or (grpaddr != 0 and grpaddr != self.current_tgid): # only consider data for current call
                return updated

            if encrypted >= 0 and algid >= 0 and keyid >= 0: # log and save encryption information
                with self.site.talkgroups_mutex:
                    if self.debug >= 5 and (algid != self.talkgroups[self.current_tgid]['algid'] or keyid != self.talkgroups[self.current_tgid]['keyid']):
                        sys.stderr.write('%s [%d] encrypt info: tg=%d, algid=0x%x, keyid=0x%x\n' % (log_ts.get(), self.msgq_id, self.current_tgid, algid, keyid))
                    self.talkgroups[self.current_tgid]['encrypted'] = encrypted
                    self.talkgroups[self.current_tgid]['algid'] = algid
                    self.talkgroups[self.current_tgid]['keyid'] = keyid

            updated += self.site.update_talkgroup_srcaddr(curr_time, self.current_tgid, srcaddr)
            
            #self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'crypt_behavior', 'behavior': self.crypt_behavior})

            if self.crypt_behavior > 1:
                if self.talkgroups[self.current_tgid]['encrypted'] == 1:
                    updated += 1
                    if self.debug > 1:
                        sys.stderr.write('%s [%d] skipping encrypted tg(%d)\n' % (log_ts.get(), self.msgq_id, self.current_tgid))
                    self.add_skiplist(self.current_tgid, curr_time + TGID_SKIP_TIME)

        elif m_type == -4: # P25 sync established
            if self.tune_ts is not None:
                if self.debug > 1:
                    sys.stderr.write('%s [%d] sync established, tuning time %f seconds\n' % (log_ts.get(), self.msgq_id, (time.time() - self.tune_ts)))
                self.tune_ts = None

            if self.current_tgid is None:
                if self.site.has_cc(self.msgq_id):
                    self.site.sync_cc()
            else:
                self.vc_retries = 0
            return updated

        elif m_type >= 0: # Channel Signaling (m_type is duid)
            s = msg.to_string()
            nac = get_ordinals(s[:2])   # first two bytes are NAC
            s = s[2:]
            if (nac != 0xffff) and (nac != self.site.get_nac()):
                return updated

            if   m_type ==  3: # call termination, no release
                pass

            elif m_type == 15: # call termination, with release
                self.expire_talkgroup(reason="duid15")
                updated += 1

            elif m_type == 16: # MAC_PTT
                mi    = get_ordinals(s[0:9])
                algid = get_ordinals(s[9:10])
                keyid = get_ordinals(s[10:12])
                sa    = get_ordinals(s[12:15])
                ga    = get_ordinals(s[15:17])
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] mac_ptt: mi: %018x algid: %02x keyid:%04x ga: %d sa: %d\n' % (log_ts.get(), m_rxid, mi, algid, keyid, ga, sa))
                updated += self.site.update_talkgroup_srcaddr(curr_time, ga, sa)
                if algid != 0x80: # log and save encryption information
                    with self.site.talkgroups_mutex:
                        if ga in self.talkgroups:
                            if self.debug >= 5 and (algid != self.talkgroups[ga]['algid'] or keyid != self.talkgroups[ga]['keyid']):
                                sys.stderr.write('%s [%d] encrypt info: tg=%d, algid=0x%x, keyid=0x%x\n' % (log_ts.get(), self.msgq_id, ga, algid, keyid))
                            self.talkgroups[ga]['encrypted'] = 1
                            self.talkgroups[ga]['algid'] = algid
                            self.talkgroups[ga]['keyid'] = keyid
                        else:
                            if self.debug >= 5:
                                sys.stderr.write('%s [%d] encrypt info: unknown tg=%d, algid=0x%x, keyid=0x%x\n' % (log_ts.get(), self.msgq_id, ga, algid, keyid))
                    if self.crypt_behavior > 1:
                        updated += 1
                        if self.debug > 1:
                            sys.stderr.write('%s [%d] skipping encrypted tg(%d)\n' % (log_ts.get(), self.msgq_id, ga))
                        self.add_skiplist(ga, curr_time + TGID_SKIP_TIME)

            elif m_type == 17: # MAC_END_PTT
                sa    = get_ordinals(s[12:15])
                ga    = get_ordinals(s[15:17])
                if self.debug >= 10:
                    sys.stderr.write('%s [%d] mac_end_ptt: ga: %d sa: %d\n' % (log_ts.get(), m_rxid, ga, sa))
                self.site.update_talkgroup_srcaddr(curr_time, ga, sa)
                self.expire_talkgroup(reason="duid15")
                updated += 1

        return updated

    def rx_mot_talker_alias_header(self, sn, bn, ta_len, payload):
        if self.mot_talker_alias is None:
            self.mot_talker_alias = mot_talker_alias(self.debug, self.msgq_id)
        self.mot_talker_alias.rx_header(sn, bn, ta_len, payload)

    def rx_mot_talker_alias_block(self, sn, bn, bit_count, payload):
        if self.mot_talker_alias is None:
            return
        self.mot_talker_alias.rx_block(sn, bn, bit_count, payload)

    def add_skiplist(self, tgid, end_time=None):
        if self.current_stream is not None:
            self.current_stream.add_skiplist(tgid, end_time)

    def expire_talkgroup(self, tgid=None, update_meta = True, reason="unk", auto_hold = True):
        if self.current_stream is not None:
            self.current_stream.expire_talkgroup(tgid, update_meta, reason, auto_hold)
            self.release_stream()

        self.current_tgid = None
        self.current_slot = None
        self.fa_ctrl({"tuner": self.msgq_id, "cmd": "call_end"})    # Drop any persistent ESS data held in the receiver

        if reason != "preempt":                                     # Do not idle receiver if in middle of tuning to a different tgid
            self.idle_rx()

    def get_status(self):
        if self.debug > 10 and (self.current_tgid is not None or self.current_stream is not None):
            sys.stderr.write("%s [%d] get_status: receiver status current_tgid=%s, current_slot=%s, current_stream=%s\n" % (log_ts.get(), self.msgq_id, self.current_tgid, self.current_slot, (self.current_stream.id if self.current_stream is not None else "None")))

        if self.talkgroups is None:
            _tgid = self.current_tgid
            cc_tag = "Control Channel" if self.site.has_cc(self.msgq_id) else "Idle" if self.tuner_idle else None
            d = {}
            d['name'] = self.name
            d['freq'] = self.tuned_frequency
            d['tdma'] = self.current_slot
            d['tgid'] = _tgid
            d['site'] = self.site.sysname
            d['system'] = self.site.system.name if self.site.ns_valid else None
            d['tag'] = cc_tag
            d['srcaddr'] = 0
            d['svcopts'] = 0
            d['srctag'] =  ""
            d['encrypted'] = 0
            d['emergency'] = (d['svcopts'] >> 7) & 0x1
            d['hold_tgid'] = 0
            d['mode'] = None
            d['msgqid'] = self.msgq_id
            d['strid'] = None
        else:
            with self.site.talkgroups_mutex:
                _tgid = self.current_stream.hold_tgid if self.current_stream is not None and self.current_stream.hold_tgid is not None else self.current_tgid
                cc_tag = "Control Channel" if self.site.has_cc(self.msgq_id) else "Idle" if self.tuner_idle else None
                d = {}
                d['name'] = self.name
                d['freq'] = self.tuned_frequency
                d['tdma'] = self.current_slot
                d['tgid'] = _tgid
                d['site'] = self.site.sysname
                d['system'] = self.site.system.name if self.site.ns_valid else None
                d['tag'] = self.talkgroups[_tgid]['tag'] if _tgid is not None else cc_tag
                d['srcaddr'] = self.talkgroups[self.current_tgid]['srcaddr'] if self.current_tgid is not None else 0
                d['svcopts'] = self.talkgroups[self.current_tgid]['svcopts'] if self.current_tgid is not None else 0
                d['srctag'] = self.site.get_rid_tag(self.talkgroups[self.current_tgid]['srcaddr']) if self.current_tgid is not None else ""
                d['encrypted'] = self.talkgroups[self.current_tgid]['encrypted'] if self.current_tgid is not None else 0
                d['emergency'] = (d['svcopts'] >> 7) & 0x1
                d['hold_tgid'] = self.current_stream.hold_tgid if self.current_stream is not None and self.current_stream.hold_tgid is not None else 0
                d['mode'] = None
                d['msgqid'] = self.msgq_id
                d['strid'] = self.current_stream.id if self.current_stream is not None else None
        return d

    def set_stream(self, stream = None):
        self.current_stream = stream
        self.talkgroups = self.site.get_talkgroups()
        if self.current_stream.destination != "" and self.fa_ctrl is not None:
            self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'set_destination', 'destination': self.current_stream.destination})     # set audio destination
            self.destination = self.current_stream.destination

    def release_stream(self):
        if self.destination != "" and self.fa_ctrl is not None:
            self.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'set_destination', 'destination': ""})                                  # unset audio destination
            self.destination = ""
        if self.current_stream is not None:
            self.current_stream.receiver = None
            self.current_stream = None

