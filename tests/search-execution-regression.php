<?php
require 'data/config.php';require 'lib/frontend.php';require 'lib/search_execution.php';require 'scraper/google.php';require 'scraper/brave.php';
function verify($value,$label){if(!$value)throw new RuntimeException($label);}
// Load both real providers to catch shared-import class redeclarations.
$google=new google();$brave=new brave();
$deadline=hrtime(true)+500000000;$google->set_request_deadline($deadline);$brave->set_request_deadline($deadline);
$br=new ReflectionClass($brave);$brave->set_request_deadline($deadline+1000000000);
verify($br->getProperty('request_deadline')->getValue($brave)===$deadline,'Deadline never expands');
$brave->set_request_deadline(hrtime(true)-1);
try{$br->getMethod('remaining_network_ms')->invoke($brave);throw new LogicException('Expired budget allowed');}catch(RuntimeException $e){}
class provider_fixture {
 public int $calls=0;public int $deadline=0;public int $deadline_set_at=0;public array $received=[];public bool $fail=false;
 public function set_request_deadline(int $deadline):void {$this->deadline=$deadline;$this->deadline_set_at=hrtime(true);}
 public function web($get):array {$this->calls++;$this->received=$get;if($this->fail)throw new RuntimeException('Google temporarily rate-limited this instance.');return ['web'=>[]];}
 public function image($get):array {$this->web($get);return ['image'=>[],'npt'=>null];}
}
class execution_frontend extends frontend {
 public provider_fixture $alternative;public int $selected=0;public int $selection_delay_us=0;
 public function __construct(){$this->alternative=new provider_fixture();}
 public function getscraperfilters($page){$this->selected++;if($this->selection_delay_us>0)usleep($this->selection_delay_us);return [$this->alternative,['s'=>['option'=>'_SEARCH'],'scraper'=>['option'=>['brave'=>'Brave']],'view'=>['option'=>['grid'=>'Grid','filmstrip'=>'Filmstrip']],'quality'=>['option'=>['preview'=>'Preview','high'=>'High']],'nsfw'=>['option'=>['yes'=>'Yes','no'=>'No']],'newer'=>['option'=>'_DATE'],'format'=>['option'=>['any'=>'Any','gif'=>'GIF']]]];}
}
// A provider selection is also the user's consent boundary.
foreach (['web', 'images'] as $page) {
 $f=new execution_frontend();$provider=new provider_fixture();
 $get=['s'=>'GNU Guix','scraper'=>'google','npt'=>false];$filters=[];$_GET=$get;
 $results=search_execution::run($provider,$get,$page);
 verify($f->selected===0 && $provider->calls===1,'Genuine empty result is success');
 $provider->fail=true;$saved=$_GET;
 try { search_execution::run($provider,$get,$page); throw new LogicException('Provider failure suppressed'); }
 catch (RuntimeException $e) { verify(str_contains($e->getMessage(),'rate-limited'),'Provider reason retained'); }
 verify($f->selected===0 && $f->alternative->calls===0,'No query is sent to Brave without consent');
 verify($get===$saved && $_GET===$saved,'No route or query mutation on failure');
}
class parser_failure_fixture {
 public function __construct(public Throwable $failure){}
 public function web($get):array {throw $this->failure;}
}
$parser_failures=[];
foreach([new Error('private-parser-fixture-marker'),new TypeError('private-parser-fixture-marker')]as $failure){
 $writes=[];$read=fn($key)=>false;$write=function($key,$value,$ttl)use(&$writes){$writes[]=[$key,$value,$ttl];};
 try{search_guard::run(new parser_failure_fixture($failure),'web',['npt'=>false],$read,$write);$parser_failures[]='Parser failure was accepted as success';}
 catch(RuntimeException $e){
  if($e->getMessage()!=='The provider returned an unsupported response. Retry later or choose another provider.')$parser_failures[]='Parser failure did not produce a safe controlled message';
 }
 catch(Error $e){$parser_failures[]='Parser '.get_class($failure).' escaped the HTML search guard';}
 verify($writes===[],'Parser errors do not create a transport cooldown');
}
$query_error=new InvalidArgumentException('Choose an available format.');
try{search_guard::run(new parser_failure_fixture($query_error),'web',['npt'=>false],fn($key)=>false,fn()=>null);throw new LogicException('Invalid query accepted');}
catch(InvalidArgumentException $e){verify($e===$query_error,'Ordinary query exceptions remain unchanged');}
verify($parser_failures===[],implode("\n",$parser_failures));
$query='Guix + documentação';
[$title,$actions]=(new frontend())->provider_recovery('rate-limiting',[
 's'=>$query,'scraper'=>'google','npt'=>'upstream-cursor','country'=>'br','nsfw'=>'no'
],'web');
verify($title==='Google is temporarily unavailable','Google upstream limit is not presented as an empty query');
verify(str_contains($actions,'Choosing another provider sends the search to that provider.'),'Alternate provider receives query only after the visitor chooses it');
verify(preg_match('~href="([^"]+)"[^>]*>Search with Yandex</a>~',$actions,$choice)===1,'Explicit alternate provider link is available');
parse_str(parse_url(html_entity_decode($choice[1]),PHP_URL_QUERY),$alternate);
verify(($alternate['s']??null)===$query && ($alternate['scraper']??null)==='yandex' && ($alternate['nsfw']??null)==='no','Alternate preserves query and safe shared preference');
verify(!isset($alternate['npt'],$alternate['country']) && !array_key_exists('npt',$alternate) && !array_key_exists('country',$alternate),'Provider-specific filters and continuation are not forwarded');
verify(preg_match('~href="([^"]+)" rel="noreferrer noopener" referrerpolicy="no-referrer">Search directly on Google</a>~',$actions,$direct)===1,'Explicit direct Google link is available');
verify(parse_url(html_entity_decode($direct[1]),PHP_URL_HOST)==='www.google.com','Direct action goes to the fixed Google domain');
parse_str(parse_url(html_entity_decode($direct[1]),PHP_URL_QUERY),$external);
verify($external===['q'=>$query],'Only the query is sent to Google directly, not internal state');
verify(!str_contains($actions,'<script')&&!str_contains($actions,'ping='),'The outbound action never fires automatically');
$table=(new frontend())->drawanswertable(['<b>Label</b>' => '<em>Value & text</em>', 'Number' => 10, 'Invalid' => []]);
verify($table==='<table><tr><td>&lt;b&gt;Label&lt;/b&gt;</td><td>&lt;em&gt;Value &amp; text&lt;/em&gt;</td></tr><tr><td>Number</td><td>10</td></tr></table>','Provider table cells are escaped as text and invalid rows are ignored');
echo "PASS: selected provider only, escaped answer table, controlled failures, direct and alternative actions.\n";
