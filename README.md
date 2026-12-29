# Prova de conceito HUI no Pro Tools para Windows

## Janela Nivelar voz

Abre uma cópia local da sessão no Pro Tools, com o loopMIDI e o HUI configurados e o Loudness Probe carregado no PatchWork do Master Fader `Medicao pos-fader`. Deixa as restantes pistas de áudio silenciadas e em **Read**. Na pista de voz, seleciona o excerto desde **0:00**, liga **Volume** na janela Automation e coloca a pista em **Touch**. A primeira versão da janela usa sessões a 48 kHz com as pistas no primeiro banco HUI.

Para preparar uma instalação num PC Windows com Python 3.11 e `ffmpeg` e `ffprobe` no `PATH`, executa na pasta do projeto:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install 'py-ptsl==601.1.0'
```

Abre **Abrir Nivelar Voz.cmd**, indica o JSON de calibração HUI e escolhe a pista e o alvo integrado. **Iniciar** exporta a referência, calcula a curva e escreve-a no fader. Durante a reprodução, a janela mostra LUFS momentâneos, LUFS integrados e ganho. **Parar** ou **Esc** liberta o fader e para a reprodução. Se interromperes a meio, podes desfazer no Pro Tools os pontos já escritos antes de repetir.

Ao terminar, os botões **Ouvir antes** e **Ouvir depois** abrem as exportações do Pro Tools. Os dois WAV, a prévia e a telemetria ficam numa pasta `Nivelamento …` ao lado da sessão. Para editar, muda a pista para **Read** e mostra a curva **Volume** no Pro Tools.

## Primeiro ensaio HUI

O teste usa o primeiro fader do primeiro banco HUI. O terminal mostra as posições enviadas pelo Pro Tools e pode executar uma sequência de seis segundos. Durante a reprodução em modo **Touch**, o teste é verificar se o próprio Pro Tools escreve essa sequência na curva nativa de volume.

## Preparação

1. Instala e abre o Pro Tools Intro. Cria uma sessão local descartável com uma única pista de áudio mono. Uma pista vazia chega para verificar o movimento e a curva. Para ouvir o efeito, podes gravar alguns segundos de voz nessa pista. Deixa pelo menos 15 segundos livres para reprodução.
2. No [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html), cria as portas `HUI PT to App` e `HUI App to PT` e mantém a aplicação aberta.
3. Abre o PowerShell nesta pasta e verifica que o Windows encontra as duas portas.

   ```powershell
   python .\hui_poc.py --list
   python .\hui_poc.py --log hui.log
   ```

4. No Pro Tools, abre **Setup → Peripherals → MIDI Controllers**. Configura a primeira linha assim e carrega em **OK**. [Guia da Avid](https://apps.avid.com/ProToolsHelp/version2025.12/enu/Content/Pro%20Tools%20Reference%20Guide/Part2_System_Configuration/MIDI_Controllers.htm)

   | Campo | Valor |
   | --- | --- |
   | Type | `HUI` |
   | Receive From | `HUI App to PT` |
   | Send To | `HUI PT to App` |
   | # Ch’s | `8` |

## Teste

1. **Ligação e leitura.** Confirma que o terminal indica `HUI ping received and answered`. Com o transporte parado, move ligeiramente o fader da única pista no Pro Tools. Espera ver `RX fader 1` com um valor que acompanha o movimento. Deixa o fader perto de 0 dB.
2. **Movimento.** Com a reprodução parada, dá foco ao terminal e carrega em **D**. Tens cinco segundos para voltar ao Pro Tools. O fader deverá descer e subir duas vezes ao longo de seis segundos. Carrega em **Esc** durante esta primeira passagem para testar a interrupção e confirma que a sequência para. Podes usar Esc com o Pro Tools em primeiro plano.
3. **Escrita.** Confirma em **Window → Automation** que **Volume** está habilitado. Na pista de teste, seleciona o modo **Touch** e a vista **Volume**. Carrega em **D** no terminal e inicia a reprodução no Pro Tools durante os cinco segundos de preparação. Observa o fader e a curva de volume. [Guia da Avid sobre escrita de automação](https://apps.avid.com/ProToolsHelp/versioncurrent/enu/Content/Pro%20Tools%20Reference%20Guide/Part9_Mixing/Writing_Automation.htm)
4. **Verificação.** Quando o terminal indicar `Fader 1 released`, para a reprodução, volta ao início e muda a pista para **Read**. Confirma que existem pontos de automação na faixa **Volume**. Guarda a sessão de teste. Quando terminares, desativa a linha HUI em **Peripherals**, carrega em **Q** no terminal e reabre a sessão para confirmar que a curva ficou gravada e que o fader a segue ao reproduzir.

**Esc** cancela a passagem e envia a libertação do fader se este estiver em toque. O Pro Tools continua a reproduzir. **Q** no terminal encerra o script. O script espera pelo heartbeat e pela posição do fader antes de aceitar uma passagem. Os números das mensagens `RX fader 1` são posições HUI brutas de 14 bits.

## Diagnóstico

| Observação | Verificação |
| --- | --- |
| As portas não aparecem em `--list` | Confirma que o loopMIDI está aberto, com as duas portas criadas e com os nomes exatos. |
| As portas aparecem em `--list`, mas o Pro Tools só mostra `none` | Guarda a sessão e reabre o Pro Tools com o loopMIDI a correr. Neste teste, as portas apareceram depois de reabrir a aplicação, com o sufixo `[Emulado]`. Se o Pro Tools mostrar a entrada em **Setup → MIDI → Input Devices**, confirma que está habilitada. |
| O menu **Type** não mostra **HUI** | Regista a versão e edição em **Help → About Pro Tools**. A prova de conceito precisa desta opção ativa. |
| O terminal não mostra `HUI ping received and answered` | Confirma a direção das portas em **Peripherals**. `Send To` é a saída do Pro Tools. |
| Há ping, mas o fader não envia posição | Confirma que a pista é a primeira da sessão e move o fader com o transporte parado. |
| O fader mexe e a curva não aparece | Confirma que o transporte está em reprodução durante a passagem, que a pista está em **Touch**, que a vista é **Volume** e que a escrita de Volume está habilitada. |

Para ver os bytes MIDI enviados e recebidos, corre `python .\hui_poc.py --trace --log hui.log`. O diagnóstico usa o formato de mensagens descrito na [referência experimental de HUI](https://forum.bome.com/uploads/short-url/aX7AWqj6FpgMiEMQi0kACDDTSSi.pdf).

## Resultado observado

No Pro Tools Intro 2026.11.2, o script recebeu a posição do fader e o Pro Tools acompanhou a sequência enviada por HUI. Durante a reprodução em **Touch**, apareceram duas descidas na curva **Volume** de `Audio 1`, entre cerca de 0:13 e 0:20 da sessão `Teste HUI`. Depois de guardar e reabrir o `.ptx`, os pontos continuaram visíveis em **Edit**, com a pista em **Read**.

Numa passagem posterior em **Read**, Esc no terminal interrompeu os movimentos em curso. A data de gravação do `.ptx` manteve-se igual. Também foi confirmada a deteção de Esc com o Pro Tools em primeiro plano, com a reprodução parada.

## Consulta da sessão por PTSL

`ptsl_probe.py` usa a API de scripting da Avid para consultar o nome da sessão aberta e os nomes, tipos e identificadores das pistas. A consulta é independente das portas MIDI. A versão de `py-ptsl` abaixo é compatível com o Python 3.11 deste computador.

Num PowerShell com acesso à porta local do Pro Tools, abre a sessão de teste e corre os comandos a partir desta pasta.

```powershell
$ptslVenv = Join-Path $env:TEMP 'protools-ptsl-venv'
python -m venv $ptslVenv
$ptslPython = Join-Path $ptslVenv 'Scripts\python.exe'
& $ptslPython -m pip install 'py-ptsl==601.1.0'
& $ptslPython .\ptsl_probe.py
```

## Medição de loudness pós-fader

`Teste LUFS` é uma cópia da sessão HUI com um tom mono de 1 kHz, 30 segundos, 48 kHz e 24 bits. A referência da saída `Headphones 1-2`, exportada pelo Pro Tools e medida com o filtro `ebur128` do FFmpeg, passou de **−23,1 LUFS momentâneos** para **−28,6** durante a automação e regressou a **−23,1**. O integrado da passagem foi **−23,5 LUFS**.

O VST3 em `loudness/ProToolsLoudnessProbe.vst3` passa o áudio sem ganho ou atraso introduzido pelo analisador. Uma fila pré-alocada transporta as amostras para outra thread, onde o `libebur128` calcula momentâneo, curto prazo, integrado, true peak e LRA. A memória partilhada publica apenas valores de medição, a contagem de amostras e a contagem de frames descartados. Há um medidor por processo nesta versão.

Para medir dentro do Pro Tools, abre `Teste LUFS`, insere o PatchWork estéreo no Master Fader `Medicao pos-fader` e, num slot em série, usa **Load VST3** para abrir `loudness/ProToolsLoudnessProbe.vst3/Contents/x86_64-win/ProToolsLoudnessProbe.vst3`. A demo do PatchWork pode passar temporariamente o sinal sem executar os plug-ins alojados. [Guia do PatchWork](https://bluecataudio.com/Doc/Product_PatchWork/)

No PowerShell, obtém o PID de `ProTools.exe`. A leitura passiva não precisa da biblioteca PTSL. O teste integrado usa o mesmo ambiente Python PTSL acima e guarda um CSV com a passagem de calibração.

```powershell
$proToolsId = (Get-Process -Name ProTools).Id
python .\loudness\read_meter.py $proToolsId --seconds 30
& $ptslPython .\loudness\live_test.py $proToolsId '.\Teste LUFS\Medicao em direto.csv'
```

### Compilar e validar o VST3

O projeto usa o SDK VST3 da Steinberg 3.8.1 (`3cdf9ca5d1f5b1b21e0a86832aa4abe55607bd96`), com submódulos, e o `libebur128` 1.2.6. A compilação validada usou Visual Studio Build Tools 2022, Windows SDK 10.0.26100 e Ninja x64. Executa a partir de um terminal de desenvolvimento C++ x64 e adapta os dois caminhos aos teus checkouts.

```powershell
cmake -S .\loudness -B .\loudness-build -G Ninja -DCMAKE_BUILD_TYPE=Release `
  -DVST3_SDK_ROOT=C:/SDKs/vst3sdk -DEBUR128_ROOT=C:/SDKs/libebur128
cmake --build .\loudness-build --target ProToolsLoudnessProbe probe_smoke
.\loudness-build\probe_smoke.exe .\loudness-build\VST3\Release\ProToolsLoudnessProbe.vst3
```

O validador da Steinberg passou 47 testes. O teste com o host mínimo confirmou igualdade amostra a amostra, leitura de **−23,05 LUFS** e **−20 dBTP** no tom de calibração e a resposta a uma descida de 6 dB, com zero frames descartados.

No Pro Tools Intro 2026.11.2, o VST3 alojado no PatchWork do Master Fader produziu 305 leituras durante a calibração, com zero frames descartados. O momentâneo passou de **−23,10** para **−28,65 LUFS** e regressou a **−23,10 LUFS**. O integrado foi **−23,59 LUFS**, o true peak **−23,11 dBTP** e o LRA **2,60 LU**. Os dados da passagem estão em `Teste LUFS/Medicao em direto.csv`.

## Correção em circuito fechado numa pista

`closed_loop.py` usa como ponto de partida a diferença para **−23 LUFS** no sinal completo. Durante a reprodução ajusta o ganho a partir do loudness integrado pós-fader, com um ajuste adicional limitado a ±0,5 dB. O ganho varia até 1 dB/s e fica dentro da escala HUI medida, do limite de ±6 dB e da margem de true peak. Durante o silêncio mantém o último ganho. O Pro Tools escreve os movimentos na faixa **Volume** em modo **Touch**. Esc liberta o fader e interrompe a passagem.

### Reproduzir a experiência

1. Cria `Teste Correcao LUFS/Teste Correcao LUFS.ptx` como sessão descartável a 48 kHz. Cria primeiro a pista mono `Sinal de teste` e depois o Master Fader estéreo `Medicao pos-fader`, ambos no mesmo caminho de saída. Importa o WAV abaixo para o início de `Sinal de teste`, com o fader em unidade e sem automação anterior.
2. Exporta os primeiros 57 segundos da saída do Pro Tools antes da correção. Mede o integrado e o true peak com `ffmpeg -i Antes.wav -af ebur128=peak=true -f null NUL`. Coloca o VST3 no PatchWork do Master Fader.
3. Com `Sinal de teste` em **Read**, executa `calibrate`. O teste mede a resposta do fader em torno da posição inicial. Se o script ainda não recebeu a posição HUI, usa `--unity-position` com o valor observado nos logs para esta pista a 0 dB. Este ensaio usou 12256.
4. Muda a pista para **Touch**, mostra **Volume** em **Edit** e corre `run` com os valores da medição de referência. Durante a passagem, em **Window → Arrange → Tile Vertical**, podes observar a curva e o fader em simultâneo. O script aguarda a consolidação da automação após Stop e guarda a sessão.
5. Volta a **Read**, retira o insert PatchWork do Master Fader, guarda e reabre a sessão. Exporta o mesmo intervalo e mede-o de novo no FFmpeg. O `.ptx` final contém a curva editável.

```powershell
New-Item -ItemType Directory '.\Teste Correcao LUFS' -Force
python .\loudness\generate_test_signal.py '.\Teste Correcao LUFS\Sinal de teste.wav'
$proToolsId = (Get-Process -Name ProTools).Id
& $ptslPython .\closed_loop.py calibrate $proToolsId --unity-position 12256
& $ptslPython .\closed_loop.py run $proToolsId --target -23 --before -26.1 --before-peak -23.7
```

Para testar outro excerto, prepara outra sessão descartável com as mesmas duas pistas, a 48 kHz e com o áudio a partir do início. Passa o caminho do `.ptx` em `--session` e a duração medida em `--duration`, em segundos. `--calibration` permite reutilizar o JSON quando a pista continua no mesmo fader HUI e parte da mesma posição. Cada sessão guarda a sua própria telemetria em `Correcao em direto.csv`.

Na primeira passagem completa, a leitura ao vivo terminou em **−23,14 LUFS**. O ganho máximo foi **+3,37 dB** e a posição pedida manteve-se estável nos dois intervalos de silêncio. Após retirar o analisador, guardar e reabrir a sessão, o Pro Tools confirmou a automação nativa e a nova exportação teve os seguintes valores.

| Medição | Antes | Depois de reabrir sem analisador |
| --- | ---: | ---: |
| Loudness integrado | −26,06 LUFS | −23,16 LUFS |
| True peak | −23,74 dBTP | −20,54 dBTP |
| Loudness Range | 6,49 LU | 6,59 LU |

### Ensaio com voz

Testámos 90 segundos de uma entrevista em português, do minuto 2:32 ao 4:02, numa única pista mono e com a mesma calibração HUI. O controlador terminou em **−23,08 LUFS** em direto, pediu até **+2,73 dB** de ganho e manteve o ganho durante 12,7 segundos sinalizados como pausas. [Entrevista CC0 de AnaCaroline Sousa](https://commons.wikimedia.org/wiki/File:ENTREVISTA.ogg)

Os dois WAV foram exportados pelo Pro Tools para a mesma saída, a 48 kHz e 24 bits. Depois de retirar o PatchWork e reabrir o `.ptx`, verificámos que a pista continuava com a automação de Volume e medimos a segunda exportação.

| Medição | Antes | Depois de reabrir sem analisador |
| --- | ---: | ---: |
| Loudness integrado | −25,52 LUFS | −23,06 LUFS |
| True peak | −8,18 dBTP | −5,70 dBTP |
| Loudness Range | 4,49 LU | 4,60 LU |

A primeira experiência usou a calibração do primeiro fader HUI. A medição do Master Fader dá o loudness da soma. Para analisar uma voz numa sessão com várias pistas de áudio, isola a pista durante a passagem.

## Prévia de nivelamento de voz com alvo integrado

`loudness/voice_ride.py` analisa uma faixa de voz mono ou estéreo a 48 kHz com o FFmpeg. Usa a mediana das passagens com voz como referência e corrige 35% da diferença que excede 1 dB, com ajuste local até ±2 dB. Mantém o ganho abaixo do limiar de voz. O ganho total está limitado a ±6 dB, com subida até 1 dB/s e descida até 2 dB/s.

```powershell
python .\loudness\voice_ride.py '.\Teste Voz\Antes.wav' '.\Teste Voz\Voz nivelada -23 suave.wav' --target -23
```

A prévia ajusta a curva inteira a partir de novas medições do WAV renderizado. Guarda o WAV e a curva em CSV quando o desvio em relação ao alvo integrado fica até 0,05 LU e o true peak respeita −1 dBTP. As passagens individuais podem ultrapassar o alvo integrado.

Nos 90 segundos da entrevista, o integrado passou de **−25,52 para −23,00 LUFS**. A gama de loudness original foi **4,49 LU**, a primeira prévia ficou em **3,39 LU** e a revisão com movimentos mais suaves ficou em **3,89 LU**. Nesta revisão, o ganho variou entre **+1,44 e +4,48 dB** e o true peak ficou em **−4,60 dBTP**.

Para escrever a prévia numa sessão descartável, prepara o mesmo áudio a partir do início na pista pretendida, com **Touch** e sem automação anterior. Mantém as outras pistas de áudio silenciadas e em **Read** e o medidor ativo no Master Fader. As pistas devem estar visíveis e ativas e caber no primeiro banco HUI. `--track` identifica a pista pelo nome e `--curve` envia a curva à medida que o medidor reporta a posição em amostras. A duração vem do último ponto do CSV. Antes de guardar, o script verifica que a pista escolhida recebeu automação e que o estado de automação das restantes pistas do ensaio se manteve.

```powershell
& $ptslPython .\closed_loop.py run $proToolsId --session '.\Teste Segunda Pista\Teste Segunda Pista.ptx' --track 'Sinal de teste' `
  --calibration '.\Teste Correcao LUFS\Calibracao HUI.json' --curve '.\Teste Voz\Voz nivelada -23 suave.csv'
```

Na passagem pelo Pro Tools Intro, enviámos **394 posições distintas ao fader** e o Pro Tools gravou a curva. Retirámos o PatchWork, guardámos e reabrimos a sessão e confirmámos a automação nativa na pista. A exportação de 90 segundos ficou em **−23,08 LUFS integrados**, **3,86 LU** de gama de loudness e **−4,78 dBTP**. Em blocos de voz de 100 ms, a diferença absoluta média de nível entre a prévia e a exportação do Pro Tools foi **0,10 dB**.

Repetimos o teste com a voz na segunda pista e um tom silenciado na primeira. A seleção pelo nome enviou a curva pelo segundo fader HUI. Depois de reabrir a sessão sem o PatchWork, apenas a segunda pista tinha automação. A exportação ficou em **−23,08 LUFS integrados**, **3,87 LU** de gama de loudness e **−4,78 dBTP**.
