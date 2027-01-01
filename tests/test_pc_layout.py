import os,sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(os.environ.get('QAQR_ARKNIGHTS_TOOLS',Path(__file__).resolve().parents[1]))/'python'))
import json
from manifest_fixture import write_root
from pc_layout import bundle_assets,current_bundles,earlier_bundle_assets,game_roots,relocations,requested_bundles,_bundle_index,_listing,_manifest
class Paths(unittest.TestCase):
 def test_wrapped_lists_tolerate_extra_rows_and_do_not_walk_the_game(self):
  from unittest.mock import patch
  import pc_layout
  root=self.roots[1]
  name='chararts/char_002_amiya.abcdef.ab'
  other='skinpack/char_007_test.ab'
  original=self.file(root,name)
  rows=[None,17,{}, {'name':name,'hash':'x','abSize':'4'}, {'name':other,'abSize':'?'}]
  data={'extra':{'versionId':'stale'},'abInfos':rows,'versionId':'26-12-23'}
  (root/'hot_update_list.json').write_text(json.dumps(data),encoding='utf-8-sig')
  with patch.object(Path,'rglob',side_effect=AssertionError('full directory scan')), \
       patch.object(Path,'glob',side_effect=AssertionError('character folder scan')):
   self.assertEqual(pc_layout.game_version(self.roots),'26-12-23')
   self.assertEqual(requested_bundles(self.roots,['pack/chararts/char_002_amiya.ab']),[('chararts/char_002_amiya.ab',original)])
   self.assertEqual(requested_bundles(self.roots,['pack/skinpack/char_002_amiya.ab']),[])
   self.assertEqual(current_bundles(self.roots,{'char_002_amiya'}),[('chararts/char_002_amiya.ab',original)])
   self.assertEqual(requested_bundles(self.roots,['char_007_test.ab']),[])
   downloaded=self.file(root,other)
   self.assertEqual(requested_bundles(self.roots,['char_007_test.ab']),[(other,downloaded)])
 def test_a_download_from_before_content_tags_is_found_while_its_content_is_the_listed_one(self):
  from pc_layout import clear_game_cache
  self.addCleanup(clear_game_cache)
  root,name=self.roots[0],'audio/sound_beta_2/voice/char_002_amiya.ab'
  file=self.file(root,name)
  def write(md5):
   (root/'hot_update_list.json').write_text(json.dumps({'versionId':'1','abInfos':[{'name':name.replace('.ab','.9929b6.ab'),'hash':'h','md5':'AB12','abSize':7}]}),encoding='utf-8')
   (root/'persistent_res_list.json').write_text(json.dumps({'abInfos':[{'name':name,'md5':md5,'abSize':7}]}),encoding='utf-8')
   clear_game_cache()
  write('ab12')
  self.assertEqual(requested_bundles(self.roots,[name]),[(name,file)])
  write('cd34')
  self.assertEqual(requested_bundles(self.roots,[name]),[])
 def test_tagged_fallback_without_a_list_uses_the_real_filename(self):
  original=self.file(self.roots[1],'avg/imgs/cg.abcdef.ab')
  self.assertEqual(requested_bundles(self.roots,['wrapper/imgs/cg.ab']),[('avg/imgs/cg.ab',original)])
 def test_numeric_revision_and_pending_manifest_do_not_fall_back_to_older_bindings(self):
  from pc_layout import game_version,operator_parts,clear_game_cache
  self.addCleanup(clear_game_cache)
  exe=self.root/'Arknights.exe';exe.write_bytes(b'')
  data=self.root/'Arknights_Data'
  installed=data/'StreamingAssets/AB/Windows';download=data/'PersistentData/Bundles'
  write_root(installed,9,['avg/characters/avg_1_old_1.ab'],[('old',0)],files=False)
  write_root(download,10,['avg/characters/avg_1_new_1.ab'],[('new',0)],files=False)
  file=download/'hot_update_list.json';listing=json.loads(file.read_bytes())
  manifest=download/listing['manifestName'];listing['manifestName']='a'*32+'.idx'
  file.write_text(json.dumps(listing),encoding='utf-8')
  self.assertEqual(game_version(game_roots(str(exe))),'10')
  self.assertEqual(operator_parts(str(exe)),{})
  manifest.rename(download/listing['manifestName'])
  self.assertEqual(operator_parts(str(exe)),{'char_1_new':['avg/characters/avg_1_new_1.ab']})
 def test_unchanged_bundles_skip_asset_lookup_and_shared_assets_are_ambiguous(self):
  from unittest.mock import patch
  class NoScan(dict):
   def values(self):raise AssertionError('full asset scan')
  with patch('pc_layout.bundle_assets',return_value=NoScan({'a.ab':('a.ab',['same'])})):
   self.assertEqual(relocations(self.roots,['a.ab'],{'a.ab':['same']}),{})
  write_root(self.roots[1],'26-12-26',['a.ab','b.ab'],[('same',0),('Same',1)],files=False)
  self.assertEqual(relocations(self.roots,['old.ab'],{'old.ab':['same']}),{})
 def test_operator_index_uses_story_aliases_and_only_prefabs(self):
  from pc_layout import operator_parts,clear_game_cache
  self.addCleanup(clear_game_cache)
  exe=self.root/'Arknights.exe';exe.write_bytes(b'')
  root=self.root/'Arknights_Data/StreamingAssets/AB/Windows'
  story='avg/characters/avgnew_char_1013_spchen_1.ab'
  write_root(root,'1',[story,'ui/noise.ab','chararts/char_1013_chen2.ab'],
             [('actor',0),('irrelevant',1),('illust_char_1013_chen2_2.prefab',2)],files=False)
  self.assertEqual(operator_parts(str(exe)),{'char_1013_chen2':[story,'chararts/char_1013_chen2.ab::illustration::char_1013_chen2_2']})
  write_root(root,'2',['avg/characters/avg_007_closre_2.ab'],[('next',0)],files=False)
  clear_game_cache()
  self.assertEqual(operator_parts(str(exe)),{'char_4228_closur':['avg/characters/avg_007_closre_2.ab']})
 def test_multiple_files_of_one_logical_bundle_keep_manifest_order(self):
  write_root(self.roots[1],'26-12-26',['ui/demo.abcdef.ab','ui/demo.123456.ab','ui/other.ab'],
             [('first',1),('second',2),('third',0),('fourth',1)],files=False)
  assets=bundle_assets(self.roots)
  self.assertEqual(list(assets),['ui/demo.ab','ui/other.ab'])
  self.assertEqual(assets['ui/demo.ab'],('ui/demo.ab',['first','third','fourth']))
  self.assertEqual(assets['ui/other.ab'],('ui/other.ab',['second']))
 def setUp(self):
  base=Path(os.environ.get('QAQR_TEST_TMP',tempfile.gettempdir())).resolve()
  self.temp=tempfile.TemporaryDirectory(dir=base);self.root=Path(self.temp.name)
  assert self.root.resolve().is_relative_to(base)
  self.roots=[self.root/'download',self.root/'installed']
 def tearDown(self):self.temp.cleanup();_bundle_index.cache_clear();_listing.cache_clear();_manifest.cache_clear()
 def test_assets_that_moved_lead_to_the_bundle_holding_them_now(self):
  exe=self.root/'Arknights.exe';exe.write_bytes(b'');data=self.root/'Arknights_Data'
  downloaded,installed=data/'PersistentData/Bundles',data/'StreamingAssets/AB/Windows'
  # Before the update each operator had its own bundle; now one pack holds both, and a third asset went elsewhere.
  write_root(downloaded,'26-11-13',['avg/characters/avg_1_demo.ab','avg/characters/avg_2_demo.ab'],[('dyn/avg/characters/avg_1_demo.prefab',0),('dyn/avg/characters/avg_2_demo.prefab',1),('dyn/avg/characters/avg_2_extra.prefab',1)],files=False)
  write_root(installed,'26-11-22',['pkgrps/avg_pack_0.c0ffee.ab','pkgrps/avg_pack_1.beef00.ab'],[('dyn/avg/characters/avg_1_demo.prefab',0),('dyn/avg/characters/avg_2_demo.prefab',0),('dyn/avg/characters/avg_2_extra.prefab',1)])
  roots=game_roots(str(exe));self.assertEqual(roots,[installed])
  self.assertEqual(bundle_assets(roots)['pkgrps/avg_pack_0.ab'],('pkgrps/avg_pack_0.ab',['dyn/avg/characters/avg_1_demo.prefab','dyn/avg/characters/avg_2_demo.prefab']))
  remembered={key:paths for key,(_,paths) in earlier_bundle_assets(roots).items()}
  moved=relocations(roots,['avg/characters/avg_1_demo.ab','avg/characters/avg_2_demo.ab','pkgrps/avg_pack_1.ab'],remembered)
  self.assertEqual(moved,{'avg/characters/avg_1_demo.ab':('pkgrps/avg_pack_0.ab',frozenset({'dyn/avg/characters/avg_1_demo.prefab'}))})
  self.assertEqual(requested_bundles(roots,['pkgrps/avg_pack_0.ab'])[0][1],installed/'pkgrps/avg_pack_0.c0ffee.ab')
 def file(self,root,relative):
  file=root/relative;file.parent.mkdir(parents=True,exist_ok=True);file.write_bytes(b'test');return file
 def listing(self,root,version,names):
  root.mkdir(parents=True,exist_ok=True)
  (root/'hot_update_list.json').write_text(json.dumps({'versionId':version,'abInfos':[{'name':name} for name in names]}),encoding='utf-8')
 def test_tagged_file_names_resolve_by_logical_path(self):
  installed=self.roots[1]
  self.listing(installed,'26-11-22',['avg/characters/avg_1_demo.fb6d92.ab','arts/charavatars/avatar_hub.ac3494.ab'])
  avg=self.file(installed,'avg/characters/avg_1_demo.fb6d92.ab');hub=self.file(installed,'arts/charavatars/avatar_hub.ac3494.ab')
  self.file(installed,'avg/characters/avg_1_demo.ab')  # A leftover the list no longer names.
  self.assertEqual(requested_bundles(self.roots,['avg/characters/avg_1_demo.ab']),[('avg/characters/avg_1_demo.ab',avg)])
  self.assertEqual(requested_bundles(self.roots,['wrapper/avg_1_demo.ab']),[('avg/characters/avg_1_demo.ab',avg)])
  self.assertEqual(current_bundles(self.roots,set(),['charavatars_char_001_demo.png']),[('arts/charavatars/avatar_hub.ab',hub)])
 def test_downloads_older_than_the_installed_game_are_ignored(self):
  exe=self.root/'Arknights.exe';exe.write_bytes(b'');data=self.root/'Arknights_Data'
  downloaded,installed=data/'PersistentData/Bundles',data/'StreamingAssets/AB/Windows'
  self.listing(downloaded,'26-11-13-06-34-18',[]);self.listing(installed,'26-11-22-02-54-32',[])
  self.assertEqual(game_roots(str(exe)),[installed])
  from pc_layout import clear_game_cache
  self.listing(downloaded,'26-11-23-00-00-00',[]);clear_game_cache()
  self.assertEqual(game_roots(str(exe)),[downloaded,installed])
 def test_missing_download_excludes_old_skinpack_but_keeps_unchanged_install(self):
  skin='skinpack/char_002_amiya.ab';art='chararts/char_002_amiya.ab'
  for root,revision in zip(self.roots,['new','old']):
   root.mkdir()
   rows=[{'name':skin,'hash':revision},{'name':art,'hash':'same'}]
   (root/'hot_update_list.json').write_text(json.dumps({'versionId':'26-12-23','abInfos':rows}),encoding='utf-8')
  self.file(self.roots[1],skin);original=self.file(self.roots[1],art)
  self.assertEqual(requested_bundles(self.roots,[skin]),[])
  self.assertEqual(current_bundles(self.roots,{'char_002_amiya'}),[(art,original)])
  updated=self.file(self.roots[0],skin)
  self.assertEqual(requested_bundles(self.roots,[skin]),[(skin,updated)])
 def test_changed_distribution_hash_keeps_identical_installed_files_only(self):
  art='chararts/char_4228_closur.ab';skin='skinpack/char_4228_closur.ab'
  extra='arts/dynchars/char_4228_closur.ab'
  for root,revision,size in zip(self.roots,['new','old'],[5,4]):
   root.mkdir()
   rows=[{'name':art,'hash':revision,'md5':'abcd','abSize':4,'totalSize':size},
         {'name':skin,'hash':revision,'md5':revision,'abSize':4},
         {'name':extra,'hash':revision,'md5':'abcd','abSize':size}]
   (root/'hot_update_list.json').write_text(json.dumps({'versionId':'26-12-23','abInfos':rows}),encoding='utf-8')
  original=self.file(self.roots[1],art);self.file(self.roots[1],skin);self.file(self.roots[1],extra)
  self.assertEqual(requested_bundles(self.roots,[art,skin,extra]),[(art,original)])
  self.assertEqual(current_bundles(self.roots,{'char_4228_closur'}),[(art,original)])
  updated=self.file(self.roots[0],art)
  self.assertEqual(requested_bundles(self.roots,[art]),[(art,updated)])
 def test_generic_suffix_and_download_precedence(self):
  self.file(self.roots[1],'avg/imgs/cg.ab');expected=self.file(self.roots[0],'avg/imgs/cg.ab')
  self.assertEqual(current_bundles(self.roots,set(),['wrapper/imgs/cg.ab']),[('avg/imgs/cg.ab',expected)])
 def test_ambiguous_operator_basename_needs_category(self):
  for category in ('chararts','charpack'):self.file(self.roots[1],category+'/char_001_demo.ab')
  self.assertEqual(requested_bundles(self.roots,['char_001_demo.ab']),[])
  self.assertEqual(requested_bundles(self.roots,['skin/chararts/char_001_demo.ab'])[0][0],'chararts/char_001_demo.ab')
 def test_reject_unsafe_request(self):
  with self.assertRaises(ValueError):requested_bundles(self.roots,['../escape.ab'])
 def test_exact_binding_skips_whole_game_index(self):
  from unittest.mock import patch
  expected=self.file(self.roots[0],'skinpack/char_001_demo.ab')
  self.file(self.roots[1],'skinpack/char_001_demo.ab')
  with patch('pc_layout._bundle_index',side_effect=AssertionError('Whole game scan')):
   self.assertEqual(requested_bundles(self.roots,['skinpack/char_001_demo.ab']),[('skinpack/char_001_demo.ab',expected)])
 def test_material_alpha_merge_and_dimensions(self):
  from worker import texture_image
  from PIL import Image
  from types import SimpleNamespace
  def obj(image):return SimpleNamespace(read=lambda:SimpleNamespace(image=image,m_Width=image.width,m_Height=image.height,get_image_data=lambda:b'',m_TextureSettings=SimpleNamespace(m_FilterMode=1)))
  color=Image.new('RGBA',(2,1),(20,30,40,255));alpha=Image.new('RGB',(2,1));alpha.putdata([(17,17,17),(232,232,232)])
  record={'object':obj(color),'alphaObject':obj(alpha),'alphaTransformCompatible':True}
  result=texture_image(record,True)
  self.assertEqual([result.getpixel((x,0))[3] for x in range(2)],[17,232])
  self.assertEqual(result.getpixel((0,0))[:3],(20,30,40))
  record['alphaObject']=obj(Image.new('RGB',(1,1),(55,55,55)))
  self.assertEqual(texture_image(record,True).getpixel((1,0))[3],55)
  self.assertEqual(record['alphaResampling']['filter'],'bilinear')
  record['alphaTransformCompatible']=False
  with self.assertRaises(ValueError):texture_image(record,True)
if __name__=='__main__':unittest.main()
