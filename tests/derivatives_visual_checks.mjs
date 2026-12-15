// Node-only checks of the real renderer/editor/clipboard functions. No browser required.
export async function runDerivativeVisualChecks() {
    const assert = (await import('node:assert/strict')).default;
    const vm = await import('node:vm');
    const fs = await import('node:fs/promises');
    const element = tag => ({tag,children:[],value:'',listeners:{},appendChild(c){this.children.push(c);},
        addEventListener(k,fn){this.listeners[k]=fn;},reportValidity(){return !this.required||this.value!=='';},focus(){},select(){}});
    const listeners = {};
    const sandbox = {window:{dash_mantine_components:{ThemeIcon:'ThemeIcon'}, dash_iconify:{DashIconify:'DashIconify'}},
        React:{createElement:(tag,props,...children)=>({tag,props:props||{},children})},
        document:{createElement:element, addEventListener:(name, handler)=>{listeners[name]=handler;}},navigator:{}};
    vm.runInNewContext(await fs.readFile(new URL('../assets/derivatives_prototype.js',import.meta.url),'utf8'),sandbox);
    const c = sandbox.window.dashAgGridComponentFunctions;
    const text = node => node==null?'':Array.isArray(node)?node.map(text).join(' '):typeof node==='object'?text(node.children):String(node);
    const quote = (q,data={}) => c.DerivativeRfqQuote({value:q,data});
    assert.ok(quote(null).props.className.includes('missing'));
    assert.equal(text(quote(null)).trim(),'—');
    assert.ok(text(quote({value:0,unit:'Percentage',delta:0,delta_unit:'Shares'})).includes('Δ 0.00 shs / cts'));
    assert.ok(!text(quote({value:1,unit:'Percentage',delta:null})).includes('Δ'));
    assert.ok(quote({value:115,unit:'Percentage',best:true}).props.className.includes('best'));
    assert.ok(text(quote({value:115,unit:'Percentage',best:true})).includes('✓'));
    assert.ok(text(quote({value:1.2,unit:'Nominal'})).includes('nominal'));
    const leg = {id:'1',direction:'Buy',option:'Call',strike:100,ratio:100,barrier:'KO',level:null,solve:'Barrier Level'};
    const strategy = c.DerivativeRfqStrategy({value:'Call KO',data:{legs:[leg],unit:'Percentage',structure_text:'+C100 KO?'}});
    assert.ok(text(strategy).includes('+C100'));
    assert.ok(text(strategy).includes('KO?'));
    const ratio = {...leg,id:'2',direction:'Sell',strike:120,ratio:200,barrier:'None',solve:'None'};
    assert.ok(text(c.DerivativeRfqStrategy({value:'Ratio spread',data:{legs:[ratio],unit:'Percentage'}})).includes('−2C120'));
    const many = c.DerivativeRfqStrategy({value:'Custom',data:{legs:[leg,ratio,{...ratio,id:'3'},{...ratio,id:'4'},{...ratio,id:'5'}],unit:'Nominal'}});
    assert.ok(text(many).includes('+3 legs'));
    const category = c.DerivativeRfqCategory({value:'Barrier',data:{target_label:'2% · ASK'}});
    assert.ok(text(category).includes('BARRIER'));
    let opened;
    c.DerivativeRfqView({data:{id:'101',underlying:'PETR4'},setData:v=>opened=v}).props.onClick({stopPropagation(){}});
    assert.equal(opened.id,'101');
    const executionAsset = new URL('../assets/derivatives_execution.js', import.meta.url);
    vm.runInNewContext(await fs.readFile(executionAsset, 'utf8'), sandbox);
    assert.equal(c.DerivativeExecutionButton({data:{persisted:false}}), null);
    const executionButton = c.DerivativeExecutionButton({data:{persisted:true,id:89},value:'Completed',setData:v=>opened=v});
    executionButton.props.onClick({stopPropagation(){}});
    assert.equal(executionButton.props.title, 'Completed');
    assert.equal(executionButton.children[0].tag, 'svg');
    assert.equal(opened.action, 'execute');
    assert.equal(opened.id, 89);
    const actions = c.DerivativeRowActions({data:{persisted:true,id:89},value:'Completed',setData:v=>opened=v});
    assert.equal(actions.children[0].tag, c.DerivativeRfqView);
    assert.equal(actions.children[1].props['aria-label'], 'Share RFQ');
    assert.equal(actions.children[1].props['aria-haspopup'], 'dialog');
    assert.equal(actions.children[1].children[0].tag, 'svg');
    assert.equal(actions.children[1].props.disabled, true);
    assert.equal(actions.children[2].tag, c.DerivativeExecutionButton);
    assert.equal(actions.children[3], null);
    const archivedActions = c.DerivativeRowActions({
        data:{persisted:true,id:89,closed:true,can_renew:true}, setData:value=>opened=value
    });
    assert.equal(archivedActions.children[3].props['aria-label'], 'Refresh RFQ');
    archivedActions.children[3].props.onClick({stopPropagation(){}});
    assert.equal(opened.action, 'renew');
    assert.equal(opened.id, 89);
    const archive = c.DerivativeRowActions({data:{id:89},canArchive:true,setData:value=>opened=value}).children[4];
    assert.equal(archive.props['aria-label'], 'Archive RFQ');
    archive.props.onClick({stopPropagation(){}});
    assert.equal(opened.action, 'archive');
    assert.equal(opened.rfq_id, 89);
    assert.equal(actions.children[4], null);
    assert.equal(c.DerivativeRowActions({data:{persisted:true,id:90}}).children[2], null);
    assert.equal(c.ExecutionDeleteCell({data:{editable:false},node:{}}), null);
    const deleteAllocation = c.ExecutionDeleteCell({data:{editable:true},node:{}});
    assert.equal(deleteAllocation.props['aria-label'], 'Delete allocation');
    const returnAllocation = c.ExecutionDeleteCell({data:{editable:false,state:'COMPLETED'},node:{},returnTo:'Cross',completedOnly:true});
    assert.equal(returnAllocation.props['aria-label'], 'Return allocation to Cross');
    assert.equal(c.ExecutionDeleteCell({data:{editable:false,state:'COMPLETED'},node:{},returnTo:'Delta'}), null);
    assert.equal(deleteAllocation.children[0].tag, 'svg');
    const draftQuantity = c.ExecutionInputCell({data:{editable:true},node:{},colDef:{field:'executed',editable:true}});
    assert.equal(draftQuantity.props.className, 'ex-input-cell');
    assert.equal(text(draftQuantity).trim(), 'Qty');
    const lockedLimit = c.ExecutionInputCell({data:{editable:true,delta_type:'Market'},node:{},colDef:{field:'limit',editable:true}});
    assert.equal(lockedLimit.props.className, 'ex-readonly-cell');
    const otdLimit = c.ExecutionInputCell({data:{editable:true,delta_type:'OTD'},node:{},colDef:{field:'limit',editable:true}});
    assert.equal(otdLimit.props.className, 'ex-input-cell');
    const sharedStrike = c.ExecutionInputCell({
        data:{editable:true}, node:{}, valueFormatted:'51.0503', colDef:{field:'leg_1_strike',context:{sharedTerm:true}}
    });
    assert.equal(sharedStrike.props.className, 'ex-linked-cell');
    const lockedAllocation = c.ExecutionStatusCell({data:{locked:true},value:'Confirmed'});
    const partialAllocation = c.ExecutionStatusCell({data:{locked:false},value:'Partial'});
    assert.equal(lockedAllocation.props['data-label'], 'Confirmed');
    assert.equal(lockedAllocation.children[0].props.className, partialAllocation.children[0].props.className);
    assert.equal(lockedAllocation.children[1].tag, 'ThemeIcon');
    assert.equal(lockedAllocation.children[1].props['aria-label'], 'Locked');
    assert.equal(lockedAllocation.children[1].children[0].props.icon, 'tabler:lock');
    const execution = sandbox.window.dash_clientside.derivativeExecution;
    const noUpdate = {};
    sandbox.window.dash_clientside.no_update = noUpdate;
    const reopened = {id:'reopened', version:20, editable:true, ready:false, average:'30.0000'};
    let activeCell = {rowIndex:0};
    let prevented = false;
    sandbox.dash_ag_grid = {getApi: () => ({
        getEditingCells: () => activeCell ? [activeCell] : [],
        getDisplayedRowAtIndex: () => ({data:reopened}),
        stopEditing: () => sandbox.window.dashAgGridFunctions.executionSetDraftValue({
            colDef:{field:'average'}, data:reopened, oldValue:'30.0000', newValue:'32.50'
        }),
        getSelectedRows: () => [{id:'completed', editable:false}]
    })};
    listeners.mousedown({target:{closest:selector=>selector === '#ex-confirm' ? {disabled:false} : null},
        preventDefault:()=>{prevented=true;}});
    assert.equal(prevented, true);
    const confirmation = execution.confirm(1, {open:123}, '1');
    assert.deepEqual(JSON.parse(JSON.stringify(confirmation)), {
        clicks:1, open:123, stage:'1',
        rows:[{id:'reopened', version:20, edits:{average:'32.50'}}]
    });
    assert.equal(reopened.average, '32.50');
    // Editing a valid account after deselecting it must not select it for confirmation again.
    reopened.ready = true;
    assert.equal(execution.confirm(2, {open:123}, '1').rows.length, 0);
    activeCell = null;
    let editing = [{}];
    sandbox.dash_ag_grid = {getApiAsync:async () => ({getEditingCells:()=>editing})};
    assert.equal(await execution.poll(1,true), noUpdate);
    editing = [];
    assert.equal(await execution.poll(2,true), 2);
    sandbox.document.activeElement = {closest:()=>true,matches:()=>true};
    assert.equal(await execution.poll(3,true), noUpdate);
    sandbox.document.activeElement = null;
    const accountDraft = {id:'draft-1',editable:true};
    let focusedCell, startedEditor;
    sandbox.dash_ag_grid = {getApiAsync:async () => ({
        getRowNode:id=>id === accountDraft.id ? {rowIndex:2,data:accountDraft} : null,
        ensureNodeVisible:()=>{},
        setFocusedCell:(...args)=>{focusedCell=args;},
        startEditingCell:params=>{startedEditor=params;}
    })};
    assert.equal(await execution.focusDraft(accountDraft.id, [accountDraft], null, '0'), accountDraft.id);
    assert.deepEqual(focusedCell, [2,'account']);
    assert.equal(startedEditor.colKey, 'account');
    assert.equal(await execution.focusDraft(accountDraft.id, [accountDraft], accountDraft.id, '0'), noUpdate);
    const toNumber = sandbox.window.dashAgGridFunctions.executionNumber;
    assert.equal(toNumber({value:'-1234.5000'},4), '-1.234,5000');
    assert.equal(toNumber({value:'-1234.5000'},4,true), '-1,234.5000');
    assert.equal(toNumber({value:'75,0000%',node:{rowPinned:'top'}},4), '75,0000%');
    assert.equal(toNumber({value:'42.3060'},2,true), '42.31');
    const copiedFinal = execution.originalText({id:89,underlying:'PETR4',strategy:'Collar',unit:'Nominal',
        reference:'38.4600',size:'100000',size_unit:'Shares',underlying_enabled:false,
        legs:[{...ratio,strike:'42.3060'}], executionTerms:{allocation:'00001',allocationId:'a',executed:'1',
            premium:'0.4018',premiumSide:'Bid',cross:'0.3000',crossSide:'Bid',revenue:'10180.00'}});
    assert.match(copiedFinal,/Strike: 42.3060/);
    assert.match(copiedFinal,/Account: 00001/);
    assert.match(copiedFinal,/Client premium: 0.3000 Bid/);
    assert.doesNotMatch(copiedFinal,/Allocation:|Market Maker:|Gross revenue:/);
    assert.doesNotMatch(copiedFinal,/Please quote/);
    const response = c.DerivativeRfqQuote({maker:'BTG',value:{status:'PASS'},data:{persisted:true,id:89,quote_makers:['BTG']},
        setData:data=>opened=data});
    assert.equal(response.tag,'button');
    assert.equal(text(response).trim(),'Pass');
    response.props.onClick({stopPropagation(){}});
    assert.equal(opened.action,'quote');
    assert.equal(opened.maker,'BTG');
    assert.equal(c.DerivativeRfqQuote({maker:'BTG',data:{persisted:true,id:89,quote_makers:[]}}).tag,'div');
    const api = sandbox.window.dash_clientside.derivativeRfq;
    const deadline = '2027-01-10T14:30-03:00';
    for (const [time, label, state] of [
        ['13:30:00', '01:00:00', ''], ['14:24:59', '05:01', ''],
        ['14:25:00', '05:00', 'near'], ['14:29:59', '00:01', 'near'],
        ['14:30:00', 'Expired', 'expired'],
    ]) {
        const timer = api.timerState(deadline, Date.parse('2027-01-10T' + time + '-03:00'));
        assert.equal(timer.label, label);
        assert.equal(timer.state, state);
    }
    assert.equal(api.timerState(null, Date.now()).label, '—');
    const priorityOrder = sandbox.window.dashAgGridFunctions.derivativeRfqPriorityOrder;
    assert.deepEqual(['Normal', 'Urgent', 'High'].sort(priorityOrder), ['Urgent', 'High', 'Normal']);
    assert.equal(c.DerivativeRfqPriority({value:'High'}).props.title, 'High');
    const copyAction = c.DerivativeRowActions({
        data:{id:89, persisted:true, rfq_text:'RFQ #89\nPlease quote PETR4.'}, setData:value=>opened=value
    }).children[1];
    assert.equal(copyAction.props.disabled,false);
    copyAction.props.onClick({stopPropagation(){}});
    assert.equal(opened.action,'share');
    assert.equal(opened.id,89);
    const actualCopy = api.copy;
    let copiedText;
    api.copy = async value => {copiedText = value; return {copied:true};};
    sandbox.window.dash_clientside.callback_context = {triggered_id:'dp-share-copy'};
    assert.equal(await api.copySharedRfq(1, {id:89}, 'Please quote PETR4.'), '✓ RFQ text copied');
    assert.equal(copiedText, 'Please quote PETR4.');
    sandbox.window.dash_clientside.callback_context = {triggered_id:'dp-share-context'};
    assert.equal(await api.copySharedRfq(1, {id:90}, 'Other RFQ.'), '');
    api.copy = actualCopy;
    for (const [value, pending] of [[{received_rfq:true}, true], [{received_rfq:false}, false],
        [{received_rfq:true, value:0}, false], [{received_rfq:true, status:'PASS'}, false]]) {
        const cell = c.DerivativeRfqQuote({maker:'BTG', value});
        assert.equal(cell.props.className.includes('dp-quote-awaiting'), pending);
    }
    const dc=sandbox.window.dash_clientside;
    const workspace = {};
    const submissionOverlay = {hidden:false, focus(){sandbox.document.activeElement=this;}};
    const create = {focus(){sandbox.document.activeElement=this;}};
    sandbox.document.getElementById=id=>({
        'dp-modal-workspace':workspace, 'dp-submission-overlay':submissionOverlay, 'dp-create':create
    }[id]);
    sandbox.requestAnimationFrame=fn=>fn();
    assert.equal(api.submissionFocus(false), true);
    assert.equal(workspace.inert, true);
    assert.equal(sandbox.document.activeElement, submissionOverlay);
    submissionOverlay.hidden=true;
    assert.equal(api.submissionFocus(true), false);
    assert.equal(workspace.inert, false);
    assert.equal(sandbox.document.activeElement, create);

    const id=(field,leg='general')=>({type:'dp-field',field,leg});
    let draft={mode:'CREATE',data:{id:'EDIT',text:'',unit:'Nominal',underlying:'PETR4',underlying_position:'BUY',
        borrow:'N/A',rate:.1,premium:null,zero:false,side:'',
        legs:[{...ratio,id:'a',direction:'Buy',solve:'None',barrier:'None'},
              {...ratio,id:'b',direction:'Buy',solve:'None',barrier:'None'}]}};
    const edit=(field,leg,value)=>{
        const next=api.reduceFields(draft,[{id:id(field,leg),value}],'typed request');
        if(next)draft=next;
    };
    edit('direction','b','Sell');
    edit('exercise_style','b','American');
    edit('strike','b',125);
    assert.equal(draft.data.legs[1].direction,'Sell');
    assert.equal(draft.data.legs[1].strike,125);
    assert.equal(draft.data.legs[1].exercise_style,'American');
    edit('solve','b','Strike');
    edit('level','a',130);
    assert.equal(draft.data.legs[1].solve,'Strike');
    assert.equal(draft.data.legs[1].strike,null);
    edit('solve','b',null); // Transient mount values must not clear Solve.
    edit('direction','b',null);
    assert.equal(draft.data.legs[1].direction,'Sell');
    assert.equal(draft.data.legs[1].solve,'Strike');
    for (const leg of ['a','b']) {
        draft=api.reduceFields(draft,[{id:{type:'dp-leg-toggle',field:'barrier',leg},value:true}]);
    }
    edit('level','a',130);
    edit('barrier','a','KO');
    assert.equal(draft.data.legs[0].barrier,'KO');
    assert.equal(draft.data.legs[1].barrier,'KI');
    edit('reference','general',100);
    assert.equal(draft.data.legs[0].barrier_direction,'Up');
    edit('reference','general',150);
    assert.equal(draft.data.legs[0].barrier_direction,'Down');
    edit('barrier_direction','a','Up'); // Automatic field ignores attempts to override it.
    assert.equal(draft.data.legs[0].barrier_direction,'Down');
    assert.equal(api.barrierDirection('Percentage',50,101),'Up');
    assert.equal(api.barrierDirection('Percentage',200,99),'Down');
    assert.equal(api.barrierDirection('Percentage',50,100),'');
    assert.equal(api.barrierDirection('Nominal',null,101),'');
    edit('zero','b',true);
    assert.equal(draft.data.premium,0);
    edit('side','b','Ask');
    assert.equal(draft.data.side,'Ask');
    edit('underlying_position','general','SELL');
    edit('borrow','general','Market');
    assert.equal(draft.data.borrow,'N/A');
    edit('underlying_position','general','OWN');
    edit('borrow','general','Subsidized');
    assert.equal(draft.data.borrow,'Subsidized');
    edit('underlying_position','general','SELL');
    edit('rate','general',2);
    assert.equal(draft.data.rate,0.10);
    edit('underlying_position','general','BUY');
    edit('borrow','general','N/A');
    const readonly={...draft,mode:'VIEW'};
    assert.equal(api.reduceFields(readonly,[{id:id('direction','b'),value:'Buy'}]),null);
    let maturity = api.reduceFields(draft, [
        {id:id('maturity','a'), value:'2027-04-16'}, {id:id('maturity','b'), value:'2027-05-21'},
    ]);
    const changeMaturity = (leg, value) => {
        const field = leg === 'general' ? 'general_maturity' : 'maturity';
        maturity = api.reduceFields(maturity, [{id:id(field,leg), value}]) || maturity;
    };
    assert.notEqual(maturity.data.legs[0].maturity, maturity.data.legs[1].maturity);
    changeMaturity('general', '2027-06-18');
    changeMaturity('a', '2027-07-16');
    assert.ok(maturity.data.legs.every(leg => leg.maturity === '2027-06-18'));
    changeMaturity('general', '2027-08-20');
    assert.ok(maturity.data.legs.every(leg => leg.maturity === '2027-08-20'));
    changeMaturity('general', null);
    assert.ok(maturity.data.legs.every(leg => leg.maturity === '2027-08-20'));
    changeMaturity('a', '2027-07-16');
    assert.equal(maturity.data.legs[0].maturity, '2027-07-16');
    assert.equal(maturity.data.legs[1].maturity, '2027-08-20');
    dc.no_update=Symbol('no_update');
    const updates=[];
    dc.set_props=(id,props)=>updates.push({id,props});
    const footerIds = [id('quote_deadline'), id('priority')];
    const footerValues = ['14:30', 'High'];
    dc.callback_context = {triggered:footerIds.map(field => ({prop_id:JSON.stringify(field)+'.value'}))};
    const withFooter = api.applyFields(footerValues, [], [], footerIds, [], draft, 'request', []);
    assert.equal(withFooter.data.quote_deadline, '14:30');
    assert.equal(withFooter.data.priority, 'High');
    const viewFooter = api.syncForm({...withFooter, mode:'VIEW'}, null, footerIds, footerValues, [], []);
    assert.equal(updates.find(update => update.id.field === 'quote_deadline').props.readOnly, true);
    assert.equal(updates.find(update => update.id.field === 'priority').props.disabled, true);
    updates.length=0;
    api.syncForm(draft, null, footerIds, footerValues, [], [], [], [], viewFooter);
    assert.equal(updates.find(update => update.id.field === 'quote_deadline').props.value, '');
    assert.equal(updates.find(update => update.id.field === 'priority').props.value, 'Normal');
    updates.length=0;
    const ids=['a','b'].flatMap(leg=>['solve','strike','level','rebate','premium','side'].map(field=>id(field,leg)));
    const zeros = [{type:'dp-zero',leg:'a'},{type:'dp-zero',leg:'b'}];
    const syncState = api.syncForm(draft,null,ids,ids.map(()=>''),zeros,[false,false]);
    const find=(type,leg)=>updates.find(x=>x.id.type===type&&x.id.leg===leg).props;
    assert.equal(find('dp-leg-block','b').className,'dp-leg dp-leg-sell dp-leg-has-solve');
    assert.equal(find('dp-target-row','b')['data-expanded'],'true');
    assert.equal(find('dp-target-row','a')['data-expanded'],'false');
    assert.equal(find('dp-barrier-label','b').children,'Knock-in configuration');
    assert.equal(find('dp-leg-side','b').children,'Sell');
    assert.equal(find('dp-leg-side','b').className,'dp-sell');
    assert.equal(find('dp-leg-barrier-chip','b').children,'KI');
    assert.equal(find('dp-barrier-direction','a').value,'Down');
    assert.equal(find('dp-barrier-direction','a').readOnly,true);
    assert.equal(updates.find(x=>x.id==='dp-unit-label').props.children,'Nominal');
    const controls=updates.filter(x=>x.id.type==='dp-field'&&x.id.field==='solve');
    assert.equal(controls.find(x=>x.id.leg==='b').props.disabled,false);
    assert.equal(controls.find(x=>x.id.leg==='a').props.disabled,false);
    assert.equal(updates.find(x=>x.id.type==='dp-leg-toggle'&&x.id.field==='solve'&&x.id.leg==='a').props.label,'Link to existing solve');
    updates.length=0;
    assert.equal(api.syncForm(draft,null,ids,ids.map(()=>''),zeros,[false,false],[],[],syncState),dc.no_update);
    assert.ok(updates.every(update=>Object.keys(update.props).every(prop=>prop==='value'||prop==='checked')));
    const field=id('strike','a');
    dc.callback_context={triggered:[{prop_id:JSON.stringify(field)+'.value'}]};
    const applied=api.applyFields([105],[],[],[field],[],draft,'request',[]);
    assert.equal(applied.data.legs[0].strike,105);
    assert.equal(applied.data.legs[1].direction,'Sell');
    assert.equal(applied.data.legs[1].solve,'Strike');
    const toggle = (field, leg, checked, current) => {
        const id = {type:'dp-leg-toggle',field,leg};
        dc.callback_context = {triggered:[{prop_id:JSON.stringify(id)+'.checked'}]};
        return api.applyFields([],[],[checked],[],[],current,'request',[id]);
    };
    let toggled = toggle('solve','b',false,applied);
    assert.equal(toggled.data.legs[1].solve,'None');
    toggled = toggle('barrier','b',false,toggled);
    assert.equal(toggled.data.legs[1].barrier,'None');
    assert.equal(toggled.data.legs[0].barrier,'KO');
    toggled = toggle('barrier','b',true,toggled);
    assert.equal(toggled.data.legs[1].barrier,'KI');
    toggled = toggle('solve','b',true,toggled);
    assert.equal(toggled.data.legs[1].solve,'Strike');
    toggled.data.premium=0.05;toggled.data.side='Bid';
    const linked=toggle('solve','a',true,toggled);
    assert.ok(linked.data.legs.every(l=>l.solve_group===1&&l.strike===null));
    assert.equal(linked.data.premium,0.05);
    const sharedText=api.rfqText({...linked.data, unit:'Percentage'});
    assert.match(sharedText,/Shared Strike Solve X: Legs 1, 2/);
    assert.equal((sharedText.match(/Target Structure Premium/g)||[]).length,1);
    assert.match(sharedText,/0[.]05% · Bid/);
    const mixed = api.reduceFields(linked,[{id:id('solve','a'),value:'Barrier Level'}]);
    assert.equal(mixed.data.legs[0].strike,105);
    assert.equal(mixed.data.legs[0].level,null);
    assert.equal(mixed.data.legs[1].solve,'Strike');
    assert.equal(mixed.data.premium,0.05);
    assert.match(api.rfqText(mixed.data), /Shared Solve X: Leg 1 Barrier Level, Leg 2 Strike/);
    assert.equal(api.reduceFields(mixed,[{id:id('solve','a'),value:'Rebate'}]),null);
    const single=toggle('solve','b',false,linked);
    assert.equal(single.data.legs[1].solve_group,null);
    assert.equal(single.data.legs[1].strike,null);
    assert.equal(single.data.premium,0.05);
    const cleared=toggle('solve','a',false,single);
    assert.equal(cleared.data.premium,null);
    assert.equal(cleared.data.side,null);
    assert.equal(cleared.data.zero,false);
    toggled = toggle('underlying_enabled','general',false,toggled);
    assert.equal(toggled.data.underlying_enabled,false);
    assert.equal(toggled.data.underlying_position,'BUY');
    assert.ok(!api.rfqText(toggled.data).includes('Underlying position:'));
    const request=api.rfqText({id:'101',underlying:'PETR4',strategy:'Collar',reference:38.5,size:100000,
        size_unit:'Shares',borrow:'Market',unit:'Percentage',side:'Ask',zero:true,premium:0,
        legs:[{...ratio,exercise_style:'American',solve:'Strike',strike:null,maturity:'2027-02-19',rebate:null}],
        quotes:{PrivateMaker:{value:115,unit:'Percentage'}}});
    assert.ok(request.startsWith('RFQ ID: 101\n'));
    assert.ok(request.includes('SOLVE'));
    assert.ok(request.includes('Exercise: American'));
    assert.ok(!request.includes('PrivateMaker'));
    const barrierRequest=api.rfqText({...draft.data,legs:[{...draft.data.legs[0],barrier_direction:'Up'}]});
    assert.ok(barrierRequest.includes('Direction: Down'));
    let copied;
    api.copy = text => {copied=text;};
    api.copyGrid(1,[{rfq_id:'101',underlying:'PETR4',reference:38.5,strategy:'Collar',structure_text:'+P95 / −C? (%)',
        quote_label:'Strike',target_label:'0% · ASK',mm_BTG:{value:115,unit:'Percentage',delta:0,delta_unit:'Shares',best:true}}],
        [{headerName:'RFQ Information',children:[{headerName:'Trade ID',field:'rfq_id'},{headerName:'Underlying',field:'underlying'},{headerName:'Strategy',field:'strategy'},{headerName:'Quote',field:'quote_label'}]},
         {headerName:'Market Maker Quotations',children:[{headerName:'BTG',field:'mm_BTG'}]}]);
    assert.ok(copied.includes('Ref. 38.50'));
    assert.ok(copied.includes('101'));
    assert.ok(copied.includes('+P95 / −C?'));
    assert.ok(copied.includes('115.00% Δ 0.00 shs / cts [best]'));
    assert.ok(!copied.includes('[object Object]'));
    assert.ok(!copied.includes('<div'));
    const chartContainer = {};
    sandbox.document.getElementById = id => id === 'dp-payoff' ? chartContainer : null;
    let retry;
    let scheduledDraw;
    sandbox.window.setInterval = callback => { retry = callback; return 1; };
    sandbox.window.clearInterval = () => { retry = null; };
    sandbox.window.setTimeout = callback => { scheduledDraw = callback; return 1; };
    sandbox.window.clearTimeout = () => { scheduledDraw = null; };
    vm.runInNewContext(await fs.readFile(new URL('../assets/dashHighchartsRenderers.js',import.meta.url),'utf8'),sandbox);
    const chartOptions = {chart:{type:'line'},series:[{data:[[120,20],[120,0]]}]};
    const renderPayoff = dc.highcharts.renderDerivativePayoff;
    assert.equal(renderPayoff(chartOptions,false),dc.no_update);
    assert.equal(retry,undefined);
    renderPayoff(chartOptions,true);
    retry(); // Highcharts remains unavailable on the first retry.
    let rendered;
    sandbox.window.Highcharts = {seriesTypes:{line:{}},chart:(container, options)=>{ rendered = [container, options]; }};
    retry();
    assert.deepEqual(rendered,[chartContainer,chartOptions]);
    assert.equal(retry,null);
    rendered = undefined;
    renderPayoff(chartOptions,true);
    scheduledDraw();
    assert.equal(rendered,undefined); // A repeated options payload keeps the existing chart.

    const layers = [];
    const overlay = () => {
        const layer = {props:{}, attr(props){Object.assign(this.props,props);return this;},
            css(){return this;},add(){return this;},show(){this.visible=true;return this;},
            hide(){this.visible=false;return this;},getBBox(){return {width:115};}};
        layers.push(layer);
        return layer;
    };
    const handlers = {};
    Object.assign(sandbox.window.Highcharts, {
        addEvent: (_target, name, fn) => { handlers[name] = fn; return () => delete handlers[name]; },
        numberFormat: (value, places) => value.toFixed(places),
    });
    const points = [[119.5,10],[120,20],[120,0],[120,0],[120.5,0]];
    renderPayoff({...chartOptions,custom:{hoverStep:0.05}},true);
    scheduledDraw();
    rendered[1].chart.events.load.call({
        xAxis:[{getExtremes:()=>({min:119.5,max:120.5}),toValue:x=>119.5+x/100,toPixels:x=>(x-119.5)*100}],
        renderer:{path:overlay,label:overlay}, pointer:{normalize:event=>event}, container:chartContainer,
        plotLeft:0, plotTop:10, plotWidth:100, plotHeight:150,
        series:[{visible:true,name:'Combined P/L',options:{data:points}}],
    });
    handlers.pointermove({chartX:46,chartY:40});
    assert.match(layers[1].props.text,/119\.95.*19\.00/);
    handlers.pointermove({chartX:49,chartY:40});
    assert.match(layers[1].props.text,/120\.00.*0\.00/);
    assert.equal(layers[0].props.d[0][1],50);
    handlers.pointerleave();
    assert.equal(layers[0].visible,false);
    handlers.destroy();
    assert.equal(handlers.pointermove,undefined);
    return 'Derivative checks passed: form edits, solve linking, barriers, read-only controls, quote actions and plain-text copy.';
}
