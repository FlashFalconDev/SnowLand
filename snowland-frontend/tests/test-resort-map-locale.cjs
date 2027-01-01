const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),React=req('react'),ts=req('typescript'),render=req('react-dom/server').renderToStaticMarkup
function all(node,p,out=[]){if(!node||typeof node!=='object')return out;if(p(node))out.push(node);for(const child of React.Children.toArray(node.props?.children))all(child,p,out);return out}
function load(file,language){const states=[];let cursor=0;const ctx={exports:{},require:name=>{
 if(name==='react')return{...React,useMemo:fn=>fn(),useEffect:()=>{},useId:()=>':map-test:',useRef:value=>({current:value}),useState:initial=>{const index=cursor++;if(!(index in states))states[index]=typeof initial==='function'?initial():initial;return[states[index],value=>states[index]=typeof value==='function'?value(states[index]):value]}}
 if(name.includes('contexts/SiteLocale'))return require('./helpers/site-locale-harness.cjs')(React,language)
 if(name==='./SiteLink')return props=>React.createElement('a',{href:'/snowland'+props.to},props.children)
 throw Error(name)
 }};vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(root,'src/components/site',file),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2020,jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,esModuleInterop:true}}).outputText,ctx);return{groupMapMarkers:ctx.exports.groupMapMarkers,states,render:props=>{cursor=0;return ctx.exports.default(props)}}}
const knownTags=new Set()
for(const file of ['resortLegacyData.js','skiResorts.ts','resortNavigation.js']){const ast=ts.createSourceFile(file,fs.readFileSync(path.join(root,'src/data/site',file),'utf8'),99,true);function walk(n){if(ts.isPropertyAssignment(n)&&n.name.text==='tags'&&ts.isArrayLiteralExpression(n.initializer))for(const value of n.initializer.elements)if(ts.isStringLiteral(value)&&/[\u3400-\u9fff]/.test(value.text))knownTags.add(value.text);ts.forEachChild(n,walk)}walk(ast)}
const resort={slug:'tomamu',nameChinese:'QA自訂雪場',nameEnglish:'QA Resort',region:'道北',tags:['QA自訂標籤',...knownTags],heroImage:'/vite.svg',route:'/course/tomamu'}
for(const language of ['en','ja']){
 const map=load('HokkaidoMap.jsx',language),props={resorts:[resort]},tree=map.render(props),html=render(tree)
 assert.ok(html.includes(language==='en'?'Zoom in on map':'地図を拡大'))
 assert.ok(html.includes(language==='en'?'Northern Hokkaido':'道北'))
 assert.ok(html.includes('QA自訂雪場')&&html.includes('QA自訂標籤'))
 const locale=require('./helpers/site-locale-harness.cjs')(React,language)
 for(const tag of knownTags){const translated=locale.translateSiteText(language,tag);assert.notEqual(translated,tag,language+' catalog tag '+tag);assert.ok(html.includes(translated))}
 const zoom=all(tree,n=>n.type==='button'&&n.props['aria-label']===(language==='en'?'Zoom in on map':'地図を拡大'))[0]
 zoom.props.onClick();assert.ok(map.states[3]>1,'Translated zoom button must change scale')
 const marker=all(map.render(props),n=>n.type==='button'&&String(n.props['aria-label']).includes('QA自訂雪場'))[0]
 marker.props.onClick();assert.equal(map.states[0],null);marker.props.onClick();assert.equal(map.states[0],'tomamu')
 const card=load('ResortCard.jsx',language),markup=render(card.render({resort}))
 assert.ok(markup.includes(language==='en'?'View resort information':'スキー場の詳細を見る'))
 assert.ok(markup.includes('href="/snowland/course/tomamu"'));assert.ok(markup.includes('QA自訂雪場')&&markup.includes('QA自訂標籤'))
 const {region, ...resortWithoutRegion}=resort
 assert.ok(render(card.render({resort:resortWithoutRegion})).includes('href="/snowland/course/tomamu"'))
 assert.ok(render(map.render({resorts:[resortWithoutRegion]})).includes('QA自訂雪場'))
 console.log('PASS resort map/card locale',language,'zoom, marker toggle, canonical target and original custom name/tag')
}

const slugs = ['tomamu', 'kamui', 'asahikawasantapresentpark', 'pippu', 'canmore', 'mt-racey',
  'sapporo-kokusai', 'sahoro', 'rusutsu', 'furano', 'teine', 'onze', 'asari', 'kiroro'];
const resorts = slugs.map((slug) => ({...resort, slug, nameChinese: slug, nameEnglish: ''}));

for (const viewport of [{width: 342, height: 192}, {width: 1200, height: 675}]) {
  const map = load('HokkaidoMap.jsx', 'en');
  const props = {resorts};
  const groups = map.groupMapMarkers(resorts, viewport, 1);
  assert.ok(groups.length < slugs.length, 'Overlapping markers form a group before zooming');
  assert.equal(groups.reduce((total, entry) => total + entry.resorts.length, 0), 14);
  for (let x = 0; x < groups.length; x += 1) {
    for (const other of groups.slice(x + 1)) {
      assert.ok(Math.abs(groups[x].left - other.left) * viewport.width / 100 >= 44
        || Math.abs(groups[x].top - other.top) * viewport.height / 100 >= 44, '44px buttons do not overlap');
    }
  }
  map.render(props);
  map.states[5] = viewport;
  for (const [index, group] of groups.entries()) {
    for (const target of group.resorts) {
      const buttons = all(map.render(props), (node) => node.type === 'button'
        && /^(Choose from|Resort map marker:)/.test(node.props['aria-label']));
      const trigger = buttons[index];
      assert.equal(trigger.props.style.width, 44);
      if (group.resorts.length === 1 && map.states[0] === target.slug) trigger.props.onClick();
      trigger.props.onClick();
      if (group.resorts.length > 1) {
        const expanded = map.render(props);
        const chooser = all(expanded, (node) => node.type === 'section' && node.props['aria-label'] === 'Choose a resort marker')[0];
        assert.ok(chooser);
        const button = all(chooser, (node) => node.type === 'button' && node.props.children[0] === target.slug)[0];
        assert.ok(button, 'Every group member can be selected');
        button.props.onClick();
        assert.equal(map.states[6], null);
      }
      assert.equal(map.states[0], target.slug, 'Map selects ' + target.slug);
    }
  }
  const expandedAtZoom = map.groupMapMarkers(resorts, viewport, 3);
  assert.ok(expandedAtZoom.length >= groups.length, 'Zoom can separate markers');
}
console.log('PASS all 14 map markers on desktop and mobile, non-overlapping hit areas, and zoom');
