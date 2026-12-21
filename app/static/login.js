        const INSTITUTIONS = [
            { value: 'UFAL', acronym: 'UFAL', name: 'UFAL', full: 'Universidade Federal de Alagoas',    color: '#3b82f6', url: 'https://sigaa.sig.ufal.br' },
            { value: 'UFPE', acronym: 'UFPE', name: 'UFPE', full: 'Universidade Federal de Pernambuco', color: '#a855f7', url: 'https://sigaa.ufpe.br' },
            { value: 'IFAL', acronym: 'IFAL', name: 'IFAL', full: 'Instituto Federal de Alagoas',       color: '#10b981', url: 'https://sigaa.ifal.edu.br' },
        ];

        let selectedInst = null;
        let searchQuery = '';

        const wrapper = document.getElementById('instDropdown');
        const trigger = document.getElementById('dropdownTrigger');
        const badgeEl = document.getElementById('triggerBadge');
        const labelEl = document.getElementById('triggerLabel');
        const searchEl = document.getElementById('instSearch');
        const listEl = document.getElementById('optionsList');
        const hiddenInput = document.getElementById('institution-value');
        const hiddenUrlInput = document.getElementById('sigaa-url-value');
        const instNameHeader = document.getElementById('instNameHeader');

        function renderOptions() {
            const q = searchQuery.toLowerCase();
            const filtered = q
                ? INSTITUTIONS.filter(i => i.acronym.toLowerCase().includes(q) || i.full.toLowerCase().includes(q))
                : INSTITUTIONS;

            listEl.innerHTML = '';
            if (!filtered.length) {
                listEl.innerHTML = '<div style="padding:12px; color:#94a3b8; font-size:0.85rem; text-align:center;">Nenhum resultado</div>';
                return;
            }

            filtered.forEach(inst => {
                const opt = document.createElement('div');
                opt.className = 'inst-option';
                opt.innerHTML = `
                    <div class="inst-badge" style="background:${inst.color}">${inst.acronym.slice(0, 2)}</div>
                    <div class="inst-option-text">
                        <span class="inst-option-name">${inst.name}</span>
                        <span class="inst-option-full">${inst.full}</span>
                    </div>
                `;
                opt.addEventListener('click', () => selectOption(inst));
                listEl.appendChild(opt);
            });
        }

        function selectOption(inst) {
            selectedInst = inst;
            hiddenInput.value = inst.value;
            hiddenUrlInput.value = inst.url;
            badgeEl.textContent = inst.acronym.slice(0, 2);
            badgeEl.style.background = inst.color;
            labelEl.textContent = `${inst.name} — ${inst.full}`;
            
            document.documentElement.style.setProperty('--inst-accent', inst.color);
            instNameHeader.textContent = `Acesso Institucional // ${inst.name}`;
            
            wrapper.classList.remove('open');
            document.getElementById('instField').classList.remove('invalid');
            
            try { localStorage.setItem('last_institution', inst.value); } catch(e){}

            const ifalAlert = document.getElementById('ifal-discontinued-alert');
            const loginFields = document.getElementById('login-fields-container');
            const extraActions = document.getElementById('extra-login-actions');
            const statusAlert = document.getElementById('sigaa-status-alert');

            if (inst.discontinued) {
                ifalAlert.style.display = 'block';
                loginFields.style.display = 'none';
                extraActions.style.display = 'none';
                if (statusAlert) statusAlert.style.display = 'none';
            } else {
                ifalAlert.style.display = 'none';
                loginFields.style.display = 'block';
                extraActions.style.display = 'block';
                checkInstitutionStatus(inst);
            }
        }

        // Avisa quando o SIGAA da instituição escolhida está fora do ar.
        let statusRequestId = 0;

        // segundos -> "há 40 segundos" / "há 12 minutos" / "há 2h05" / "há 1 dia"
        function tempoDecorrido(segundos) {
            const s = Math.max(0, Math.floor(segundos));
            if (s < 60) return 'há ' + s + (s === 1 ? ' segundo' : ' segundos');
            const m = Math.floor(s / 60);
            if (m < 60) return 'há ' + m + (m === 1 ? ' minuto' : ' minutos');
            const h = Math.floor(m / 60);
            if (h < 24) {
                const resto = m % 60;
                return 'há ' + h + 'h' + (resto ? String(resto).padStart(2, '0') : '');
            }
            const d = Math.floor(h / 24);
            return 'há ' + d + (d === 1 ? ' dia' : ' dias');
        }

        async function checkInstitutionStatus(inst) {
            const el = document.getElementById('sigaa-status-alert');
            if (!el || !inst) return;
            const myId = ++statusRequestId;
            el.style.display = 'none';
            try {
                const resp = await fetch('/api/sigaa/status?institution=' + encodeURIComponent(inst.value));
                if (!resp.ok) return;
                const data = await resp.json();
                if (myId !== statusRequestId) return; // resposta de uma seleção anterior
                if (data && data.online === false) {
                    const desde = (typeof data.offline_for === 'number')
                        ? '<span class="alert-meta">Problema detectado ' + tempoDecorrido(data.offline_for) + '.</span>'
                        : '';
                    el.innerHTML = '<strong>O SIGAA da ' + inst.name + ' parece estar fora do ar.</strong><br>'
                        + 'Isso é um problema na própria instituição, não no Boletim App. '
                        + 'Você ainda pode tentar entrar, mas o login provavelmente vai falhar.'
                        + desde;
                    el.style.display = 'block';
                }
            } catch (e) { /* silencioso: nunca atrapalhar o login */ }
        }

        trigger.addEventListener('click', () => {
            wrapper.classList.toggle('open');
            if(wrapper.classList.contains('open')) {
                searchEl.value = '';
                searchQuery = '';
                renderOptions();
                searchEl.focus();
            }
        });

        searchEl.addEventListener('input', e => {
            searchQuery = e.target.value;
            renderOptions();
        });

        document.addEventListener('click', e => {
            if (!wrapper.contains(e.target)) wrapper.classList.remove('open');
        });

        document.getElementById('login-form').addEventListener('submit', function (e) {
            let hasError = false;
            
            ['instField', 'usernameField', 'passwordField'].forEach(id => {
                const group = document.getElementById(id);
                group.classList.remove('invalid');
                void group.offsetWidth;
            });

            if (!hiddenInput.value) {
                document.getElementById('instField').classList.add('invalid');
                hasError = true;
            }
            if (!document.getElementById('username').value.trim()) {
                document.getElementById('usernameField').classList.add('invalid');
                hasError = true;
            }
            if (!document.getElementById('password').value) {
                document.getElementById('passwordField').classList.add('invalid');
                hasError = true;
            }

            if (hasError) {
                e.preventDefault();
                return;
            }

            document.getElementById('login-overlay').classList.add('active');
        });

        const lastInstValue = localStorage.getItem('last_institution');
        const lastInst = INSTITUTIONS.find(i => i.value === lastInstValue);
        selectOption(lastInst || INSTITUTIONS[0]);

        document.getElementById('username').addEventListener('input', () => {
            document.getElementById('usernameField').classList.remove('invalid');
        });
        document.getElementById('password').addEventListener('input', () => {
            document.getElementById('passwordField').classList.remove('invalid');
        });
