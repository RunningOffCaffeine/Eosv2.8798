import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services'))
from eos_spoolman import Bridge, profile, clean

SPOOL = {'id': 7, 'remaining_weight': 400, 'filament': {'name': 'ASA Black', 'vendor': {'name': 'Example'}, 'material': 'ASA', 'diameter': 1.75, 'density': 1.08, 'settings_extruder_temp': 260, 'settings_bed_temp': 105, 'extra': {'chamber_temp': '50', 'filament_max_volumetric_speed': '15', 'nozzle_type': '"TFN"'}}}

class Tests(unittest.TestCase):
    def test_decode(self):
        p = profile(SPOOL)
        self.assertEqual((p['chamber'],p['flow'],p['nozzle_type']), (50,15,'TFN_040'))
    def test_override(self):
        s = copy.deepcopy(SPOOL); s['extra'] = {'chamber_temp': '0','nozzle_type': '"Hardened Steel"'}
        self.assertEqual((profile(s)['chamber'],profile(s)['nozzle_type']), (0,'HARDENED_040'))
    def test_bad_values(self):
        for key, value in [('chamber_temp','61'),('filament_max_volumetric_speed','NaN'),('nozzle_type','"unrecognized"')]:
            s = copy.deepcopy(SPOOL); s['filament']['extra'][key]=value
            with self.assertRaises(ValueError): profile(s)
        for val in (None,0,True):
            s = copy.deepcopy(SPOOL); s['filament']['settings_extruder_temp']=val
            with self.assertRaises(ValueError): profile(s)
    def test_missing_defaults(self):
        s = copy.deepcopy(SPOOL); s['filament']['extra']={}
        p=profile(s); self.assertEqual((p['chamber'],p['flow'],p['nozzle_type']), (0,15,'ANY'))
    def test_sanitize(self):
        self.assertNotRegex(clean('a"|\nM112; {x}'),r'["|\n;{}]')
    def test_confirm_tracking_before_load(self):
        rpc=Mock(); b=Bridge(rpc); b.ticket=1; b.mode='LOAD'
        rpc.call.return_value={'spool_id':7}; b.commit(profile(SPOOL))
        calls=rpc.call.call_args_list
        self.assertEqual(calls[-2].args[0], 'server.spoolman.post_spool_id')
        self.assertIn('_EOS_SPOOL_COMMIT',calls[-1].args[1]['script'])
    def test_failed_tracking_no_load(self):
        rpc=Mock(); b=Bridge(rpc); b.ticket=1; b.mode='LOAD'; rpc.call.return_value={'spool_id':None}
        with self.assertRaises(ValueError): b.commit(profile(SPOOL))
        self.assertFalse(any('_EOS_SPOOL_COMMIT' in str(c) for c in rpc.call.call_args_list))
    def test_stale_no_io(self):
        rpc=Mock(); b=Bridge(rpc); b.ticket=5; b.handle({'op':'confirm','ticket':4,'spool_id':7}); rpc.call.assert_not_called()
    def test_changed_profile_requires_confirmation(self):
        rpc=Mock(); b=Bridge(rpc); b.ticket=5; b.mode='LOAD'; b.selected=profile(SPOOL)
        s=copy.deepcopy(SPOOL); s['filament']['settings_extruder_temp']=250
        b.proxy=Mock(return_value=s); b.commit=Mock(); b.confirm_prompt=Mock()
        b.handle({'op':'confirm','ticket':5,'spool_id':7}); b.commit.assert_not_called(); b.confirm_prompt.assert_called_once()
    def test_archived_and_empty(self):
        for update in ({'archived':True},{'remaining_weight':0}):
            with self.assertRaises(ValueError): profile(dict(SPOOL,**update))
if __name__ == '__main__': unittest.main()
