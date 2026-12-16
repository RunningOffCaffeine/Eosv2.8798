"""Render the modified templates with Klipper-style delimiters and simulated status."""
import re
import unittest
from pathlib import Path
from jinja2 import Environment

ROOT = Path(__file__).resolve().parents[1] / 'config/MACROS'
E = Environment(block_start_string='{%',block_end_string='%}',variable_start_string='{',variable_end_string='}')

def fail(message): raise ValueError(message)

def render(name, printer, params=None):
    for file in ROOT.glob('*.cfg'):
        match = re.search(r'(?ms)^\[gcode_macro '+re.escape(name)+r'\]\n(.*?)(?=^\[|\Z)',file.read_text())
        if match:
            body = match[1].split('\ngcode:',1)[1]
            body = '\n'.join(l for l in body.splitlines() if not l or l.startswith((' ','\t')))
            return E.from_string(body).render(printer=printer,params=params or {},rawparams='',action_raise_error=fail,action_respond_info=lambda *args:'',action_call_remote_method=lambda *args,**kwargs:'')
    raise KeyError(name)

class MacroTests(unittest.TestCase):
    def setUp(self):
        self.p = {'configfile':{'settings':{'extruder':{'min_extrude_temp':170,'max_temp':300,'filament_diameter':1.75,'max_extrude_only_distance':50},'heater_bed':{'max_temp':120}}},'save_variables':{'variables':{'filament_installed_t0':'filaments_spoolman_active','filaments_spoolman_active':{'name':'ASA','spool_id':7,'extruder':260,'bed':105,'chamber':50,'flow':5,'nozzle_type':'TFN_040','diameter':1.75,'density':1.08},'eos_nozzle_installed':'TFN_040'}},'print_stats':{'state':'standby'},'pause_resume':{'is_paused':False},'gcode_macro _EOS_SPOOL_STATE':{'ticket':1,'phase':'open','paused':False,'mode':'LOAD'},'gcode_macro _USER_VARIABLES_FILAMENT_HANDLING':{'unload_length':200,'load_length':60,'purge_length':25}}
        self.args={'EXTRUDER':260,'BED':105,'CHAMBER':50,'FLOW':5,'NOZZLE_TYPE':'TFN_040','DIAMETER':1.75,'DENSITY':1.08,'SPOOL_ID':7}
    def test_valid(self): render('_EOS_SPOOL_VALIDATE',self.p,self.args)
    def test_wrong_nozzle(self):
        with self.assertRaises(ValueError): render('_EOS_SPOOL_VALIDATE',self.p,dict(self.args,NOZZLE_TYPE='HARDENED_040'))
    def test_bad_heaters(self):
        for key,value in [('BED',125),('EXTRUDER',298),('CHAMBER',65),('DIAMETER',2.85)]:
            with self.assertRaises(ValueError): render('_EOS_SPOOL_VALIDATE',self.p,dict(self.args,**{key:value}))
    def test_flow_cap_and_chunk(self):
        code=render('_EOS_FEED_FILAMENT',self.p,{'LENGTH':60,'SPEED':400})
        moves=re.findall(r'G1 E([\d.]+) F([\d.]+)',code)
        self.assertEqual(sum(float(x) for x,_ in moves),60)
        self.assertTrue(all(float(x)<=50 and 124<float(f)<125 for x,f in moves))
        self.assertIn('RESTORE_GCODE_STATE',code)
    def test_tip_restore(self):
        code=render('_EOS_UNLOAD_FILAMENT',self.p,{'TEMP':260,'FLOW':5})
        moves=re.findall(r'G1 E(-?[\d.]+) F([\d.]+)',code)
        self.assertEqual(float(moves[0][0]),10)
        self.assertEqual(sum(float(x) for x,_ in moves[1:]),-200)
        self.assertIn('RESTORE_GCODE_STATE',code)
    def test_stale(self):
        with self.assertRaises(ValueError): render('_EOS_SPOOL_GUARD',self.p,{'TICKET':2})
    def test_print_guard(self):
        self.p['print_stats']['state']='printing'
        with self.assertRaises(ValueError): render('_EOS_SPOOL_SAFE',self.p)
    def test_resume_guard(self):
        self.p['pause_resume']['is_paused']=True
        self.p['save_variables']['variables']['eos_filament_needs_load']=True
        with self.assertRaises(ValueError): render('RESUME',self.p)
    def test_commit(self):
        self.p['gcode_macro _EOS_SPOOL_STATE']['phase']='locked'
        code=render('_EOS_SPOOL_COMMIT',self.p,dict(self.args,NAME='ASA Black',MATERIAL='ASA',TICKET=1,MODE='LOAD'))
        self.assertIn('SAVE_VARIABLE VARIABLE=filaments_spoolman_active',code)
        self.assertIn('_INTERNAL_LOAD_FILAMENT',code)
if __name__=='__main__': unittest.main()
